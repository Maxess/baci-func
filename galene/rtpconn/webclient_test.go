package rtpconn

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"sync"
	"testing"
	"time"

	"github.com/pion/webrtc/v4"

	"github.com/jech/galene/conn"
	"github.com/jech/galene/diskwriter"
	"github.com/jech/galene/group"
	"github.com/jech/galene/token"
	"github.com/jech/galene/unbounded"
)

var tokens = []string{
	`{
	    "token": "a",
	    "group": "g",
	    "username": "u",
	    "permissions":["present"],
	    "expires": "2023-05-03T20:24:47.616624532+02:00"
	}`,
	`{
	    "token": "a",
	    "group": "g"
	}`,
	`{
	    "token": "a",
	    "group": "g",
            "username":""
	}`,
}

func TestParseStatefulToken(t *testing.T) {
	for i, tok := range tokens {
		var t1 *token.Stateful
		err := json.Unmarshal([]byte(tok), &t1)
		if err != nil {
			t.Errorf("Unmarshal %v: %v", i, err)
			continue
		}
		var m map[string]interface{}
		err = json.Unmarshal([]byte(tok), &m)
		if err != nil {
			t.Errorf("Unmarshal (map) %v: %v", i, err)
			continue
		}
		t2, err := parseStatefulToken(m)
		if err != nil {
			t.Errorf("parseStatefulToken %v: %v", i, err)
		}
		if !reflect.DeepEqual(t1, t2) {
			t.Errorf("Mismatch: %v, %v", t1, t2)
		}
	}
}

// blockingDiskUp models a recorder connection whose final flush cannot
// finish immediately.  It lets the protocol test distinguish detaching the
// recorder from waiting for all of its media files to be closed.
type blockingDiskUp struct {
	delLocalStarted  chan struct{}
	releaseDelLocal  chan struct{}
	delLocalReturned chan struct{}
	startOnce        sync.Once
	returnOnce       sync.Once
	releaseOnce      sync.Once
}

func (u *blockingDiskUp) AddLocal(conn.Down) error { return nil }
func (u *blockingDiskUp) DelLocal(conn.Down) bool {
	u.startOnce.Do(func() { close(u.delLocalStarted) })
	<-u.releaseDelLocal
	u.returnOnce.Do(func() { close(u.delLocalReturned) })
	return true
}
func (u *blockingDiskUp) Id() string             { return "camera" }
func (u *blockingDiskUp) Label() string          { return "camera" }
func (u *blockingDiskUp) User() (string, string) { return "user", "teacher" }
func (u *blockingDiskUp) release() {
	u.releaseOnce.Do(func() { close(u.releaseDelLocal) })
}

type diskTestUpTrack struct{}

func (*diskTestUpTrack) AddLocal(conn.DownTrack) error         { return nil }
func (*diskTestUpTrack) DelLocal(conn.DownTrack) bool          { return true }
func (*diskTestUpTrack) Kind() webrtc.RTPCodecType             { return webrtc.RTPCodecTypeAudio }
func (*diskTestUpTrack) Label() string                         { return "audio" }
func (*diskTestUpTrack) GetPacket(uint16, []byte, bool) uint16 { return 0 }
func (*diskTestUpTrack) RequestKeyframe() error                { return nil }
func (*diskTestUpTrack) Codec() webrtc.RTPCodecCapability {
	return webrtc.RTPCodecCapability{MimeType: "audio/opus", ClockRate: 48000}
}

func TestEmptyReplacementRetainsPendingForViewer(t *testing.T) {
	old := &rtpDownConnection{id: "old", requested: []string{"video"}}
	c := &webClient{
		down:      map[string]*rtpDownConnection{"old": old},
		requested: make(map[string][]string),
	}
	up := &blockingDiskUp{}
	track := []conn.UpTrack{&diskTestUpTrack{}}
	if err := pushDownConn(c, up.Id(), up, track, "old"); err != nil {
		t.Fatalf("empty replacement: %v", err)
	}
	if got := pendingReplaceFor(c, up.Id()); got != "old" {
		t.Fatalf("replacement id was not retained: %q", got)
	}
	if getDownConn(c, "old") != old {
		t.Fatal("empty replacement removed the healthy downstream")
	}
	// rtpconn clears its own replacement id after the first push.  A later
	// empty push must recover the id from this viewer's pending state.
	if err := pushDownConn(c, up.Id(), up, nil, ""); err != nil {
		t.Fatalf("second empty replacement: %v", err)
	}
	if got := pendingReplaceFor(c, up.Id()); got != "old" {
		t.Fatalf("replacement id was lost on the next push: %q", got)
	}
}

func TestNegotiatePendingClearsAfterOffer(t *testing.T) {
	pc, err := webrtc.NewAPI().NewPeerConnection(webrtc.Configuration{})
	if err != nil {
		t.Fatal(err)
	}
	defer pc.Close()
	up := &blockingDiskUp{}
	down := &rtpDownConnection{id: up.Id(), pc: pc, remote: up}
	c := &webClient{
		writeCh:        make(chan interface{}, 1),
		pendingReplace: map[string]string{up.Id(): "old"},
	}
	if err := negotiatePending(c, down, false); err != nil {
		t.Fatalf("negotiate pending replacement: %v", err)
	}
	if got := pendingReplaceFor(c, up.Id()); got != "" {
		t.Fatalf("replacement remained pending after offer: %q", got)
	}
	select {
	case message := <-c.writeCh:
		offer, ok := message.(clientMessage)
		if !ok || offer.Type != "offer" || offer.Replace != "old" {
			t.Fatalf("unexpected negotiation message: %#v", message)
		}
	case <-time.After(time.Second):
		t.Fatal("replacement offer was not sent")
	}
}

func TestNegotiatePendingKeepsReplacementWhileOfferIsInFlight(t *testing.T) {
	pc, err := webrtc.NewAPI().NewPeerConnection(webrtc.Configuration{})
	if err != nil {
		t.Fatal(err)
	}
	defer pc.Close()
	offer, err := pc.CreateOffer(nil)
	if err != nil {
		t.Fatal(err)
	}
	if err := pc.SetLocalDescription(offer); err != nil {
		t.Fatal(err)
	}
	up := &blockingDiskUp{}
	down := &rtpDownConnection{id: up.Id(), pc: pc, remote: up}
	c := &webClient{
		writeCh:        make(chan interface{}, 1),
		pendingReplace: map[string]string{up.Id(): "old"},
	}
	if err := negotiatePending(c, down, false); err != nil {
		t.Fatalf("defer pending replacement: %v", err)
	}
	if got := pendingReplaceFor(c, up.Id()); got != "old" {
		t.Fatalf("replacement was cleared before the offer was sent: %q", got)
	}
	if down.negotiationNeeded != negotiationNeeded {
		t.Fatal("deferred replacement did not mark negotiation needed")
	}
	select {
	case message := <-c.writeCh:
		t.Fatalf("unexpected duplicate offer: %#v", message)
	default:
	}
}

func TestUnrecordDetachesBeforeDiskWriterClose(t *testing.T) {
	oldDirectory := diskwriter.Directory
	diskwriter.Directory = t.TempDir()
	t.Cleanup(func() { diskwriter.Directory = oldDirectory })

	oldGroupDirectory := group.Directory
	groupDirectory := t.TempDir()
	group.Directory = groupDirectory
	t.Cleanup(func() { group.Directory = oldGroupDirectory })

	groupName := fmt.Sprintf("recording-unrecord-test-%d", time.Now().UnixNano())
	descriptionPath := filepath.Join(groupDirectory, groupName+".json")
	if err := os.WriteFile(descriptionPath, []byte("{}\n"), 0600); err != nil {
		t.Fatalf("Write group description: %v", err)
	}
	g, err := group.Add(groupName, nil)
	if err != nil {
		t.Fatalf("Add group: %v", err)
	}
	t.Cleanup(func() { group.Delete(groupName) })

	disk, err := diskwriter.New(g)
	if err != nil {
		t.Fatalf("New disk writer: %v", err)
	}
	if _, err := group.AddClient(g.Name(), disk,
		group.ClientCredentials{System: true}); err != nil {
		_ = disk.Close()
		t.Fatalf("Add disk writer: %v", err)
	}

	up := &blockingDiskUp{
		delLocalStarted:  make(chan struct{}),
		releaseDelLocal:  make(chan struct{}),
		delLocalReturned: make(chan struct{}),
	}
	if err := disk.PushConn(g, up.Id(), up,
		[]conn.UpTrack{&diskTestUpTrack{}}, ""); err != nil {
		up.release()
		_ = disk.Close()
		t.Fatalf("Push connection: %v", err)
	}
	t.Cleanup(func() {
		up.release()
		_ = disk.Close()
	})

	c := &webClient{
		group:       g,
		id:          "operator",
		permissions: []string{"record"},
		actions:     unbounded.New[any](),
	}
	done := make(chan error, 1)
	go func() {
		done <- handleClientMessage(c, clientMessage{
			Type: "groupaction",
			Kind: "unrecord",
		})
	}()

	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("unrecord: %v", err)
		}
	case <-time.After(time.Second):
		up.release()
		<-done
		t.Fatal("unrecord waited for the disk writer to close")
	}

	select {
	case <-up.delLocalStarted:
	case <-time.After(time.Second):
		t.Fatal("disk writer close was not started")
	}
	if got := g.GetClient(disk.Id()); got != nil {
		t.Fatal("RECORDING client is still in the group while closing")
	}

	up.release()
	select {
	case <-up.delLocalReturned:
	case <-time.After(time.Second):
		t.Fatal("disk writer close did not finish after being released")
	}
}
