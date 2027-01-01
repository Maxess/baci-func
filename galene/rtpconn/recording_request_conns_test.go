package rtpconn

import (
	"fmt"
	"os"
	"path/filepath"
	"sync"
	"testing"
	"time"

	"github.com/pion/webrtc/v4"

	"github.com/jech/galene/conn"
	"github.com/jech/galene/diskwriter"
	"github.com/jech/galene/group"
	"github.com/jech/galene/unbounded"
)

// blockingAddDiskUp holds the disk writer's client lock in AddLocal.  This
// models a recorder operation that cannot complete immediately, without
// changing the production disk writer just for the test.
type blockingAddDiskUp struct {
	addStarted  chan struct{}
	releaseAdd  chan struct{}
	addOnce     sync.Once
	releaseOnce sync.Once
}

func (u *blockingAddDiskUp) AddLocal(conn.Down) error {
	u.addOnce.Do(func() { close(u.addStarted) })
	<-u.releaseAdd
	return nil
}

func (*blockingAddDiskUp) DelLocal(conn.Down) bool { return true }
func (*blockingAddDiskUp) Id() string              { return "blocked" }
func (*blockingAddDiskUp) Label() string           { return "classrecording" }
func (*blockingAddDiskUp) User() (string, string)  { return "user", "teacher" }

type recordingRequestVideoTrack struct{}

func (*recordingRequestVideoTrack) AddLocal(conn.DownTrack) error { return nil }
func (*recordingRequestVideoTrack) DelLocal(conn.DownTrack) bool  { return true }
func (*recordingRequestVideoTrack) Kind() webrtc.RTPCodecType {
	return webrtc.RTPCodecTypeVideo
}
func (*recordingRequestVideoTrack) Label() string { return "video" }
func (*recordingRequestVideoTrack) GetPacket(uint16, []byte, bool) uint16 {
	return 0
}
func (*recordingRequestVideoTrack) RequestKeyframe() error { return nil }
func (*recordingRequestVideoTrack) Codec() webrtc.RTPCodecCapability {
	return webrtc.RTPCodecCapability{MimeType: "video/vp8", ClockRate: 90000}
}

func (u *blockingAddDiskUp) release() {
	u.releaseOnce.Do(func() { close(u.releaseAdd) })
}

func TestRequestConnsDoesNotBlockUnrecord(t *testing.T) {
	oldDirectory := diskwriter.Directory
	diskwriter.Directory = t.TempDir()
	t.Cleanup(func() { diskwriter.Directory = oldDirectory })
	oldGroupDirectory := group.Directory
	group.Directory = t.TempDir()
	t.Cleanup(func() { group.Directory = oldGroupDirectory })

	groupName := fmt.Sprintf("recording-request-conns-test-%d", time.Now().UnixNano())
	if err := os.WriteFile(filepath.Join(group.Directory, groupName+".json"), []byte("{}\n"), 0600); err != nil {
		t.Fatal(err)
	}
	g, err := group.Add(groupName, nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { group.Delete(groupName) })
	disk, err := diskwriter.New(g)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := group.AddClient(g.Name(), disk, group.ClientCredentials{System: true}); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if g.GetClient(disk.Id()) != nil {
			group.DelClient(disk)
		}
		_ = disk.Close()
	})

	c := &webClient{
		group:       g,
		id:          "operator",
		username:    "operator",
		permissions: []string{"record", "system"},
		actions:     unbounded.New[any](),
		up:          make(map[string]*rtpUpConnection),
	}
	if _, err := group.AddClient(g.Name(), c, group.ClientCredentials{System: true}); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { group.DelClient(c) })
	c.actions.Get()

	blocker := &blockingAddDiskUp{
		addStarted: make(chan struct{}),
		releaseAdd: make(chan struct{}),
	}
	t.Cleanup(blocker.release)
	blockerPushDone := make(chan error, 1)
	go func() {
		blockerPushDone <- disk.PushConn(g, "blocked", blocker,
			[]conn.UpTrack{&diskTestUpTrack{}, &recordingRequestVideoTrack{}}, "")
	}()
	select {
	case <-blocker.addStarted:
	case <-time.After(time.Second):
		blocker.release()
		t.Fatal("blocking disk push did not start")
	}

	// A real clientLoop handles this action before it can read the next
	// WebSocket message.  The following unrecord therefore represents the
	// next message in that same loop.
	c.up["composite"] = &rtpUpConnection{
		id: "composite", client: c, label: "classrecording",
	}
	loopDone := make(chan error, 1)
	go func() {
		if err := handleAction(c, requestConnsAction{group: g, target: disk}); err != nil {
			loopDone <- err
			return
		}
		loopDone <- handleClientMessage(c, clientMessage{Type: "groupaction", Kind: "unrecord"})
	}()

	timedOut := false
	select {
	case err := <-loopDone:
		if err != nil {
			blocker.release()
			t.Fatalf("requestConns/unrecord: %v", err)
		}
	case <-time.After(300 * time.Millisecond):
		timedOut = true
	}
	blocker.release()
	<-blockerPushDone
	if timedOut {
		<-loopDone
		t.Fatal("requestConns blocked the following unrecord")
	}
	if got := g.GetClient(disk.Id()); got != nil {
		t.Fatal("RECORDING client remains after unrecord")
	}
}
