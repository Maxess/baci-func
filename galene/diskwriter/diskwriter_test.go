package diskwriter

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/pion/webrtc/v4"

	"github.com/jech/galene/conn"
	"github.com/jech/galene/group"
	"github.com/jech/galene/rtptime"
)

func TestSanitise(t *testing.T) {
	tests := []struct{ a, b string }{
		{"Alas", "Alas"},
		{", poor Horatio", ", poor Horatio"},
		{"I/knew\\him/well", "I-slash-knew-backslash-him-slash-well"},
	}

	for _, tt := range tests {
		c := sanitise(tt.a)
		if c != tt.b {
			t.Errorf("sanitise(%v): got %v, expected %v",
				tt.a, c, tt.b)
		}
	}
}

func TestDiskFileLabelIdentifiesCompositeSegments(t *testing.T) {
	root, err := os.OpenRoot(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	defer root.Close()
	f, err := openDiskFileLabel(root, "teacher", "classrecording", "webm")
	if err != nil {
		t.Fatal(err)
	}
	name := f.Name()
	f.Close()
	if !strings.Contains(name, "-teacher@classrecording.webm") {
		t.Fatalf("label missing from recording filename: %s", name)
	}
	// The legacy helper must retain its original filename shape for old
	// recordings and for clients that do not use stream labels.
	legacy, err := openDiskFile(root, "teacher", "webm")
	if err != nil {
		t.Fatal(err)
	}
	legacyName := legacy.Name()
	legacy.Close()
	if strings.Contains(legacyName, "@") {
		t.Fatalf("legacy filename unexpectedly has a label: %s", legacyName)
	}
}

func TestAdjustOriginLocalNow(t *testing.T) {
	now := time.Now()

	c := &diskConn{
		tracks: []*diskTrack{
			{},
		},
	}
	for _, t := range c.tracks {
		t.conn = c
	}
	c.tracks[0].setOrigin(132, now, 100)

	if !c.originLocal.Equal(now) {
		t.Errorf("Expected %v, got %v", now, c.originLocal)
	}

	if c.originRemote != 0 {
		t.Errorf("Expected 0, got %v", c.originRemote)
	}

	if c.tracks[0].origin != some(132) {
		t.Errorf("Expected 132, got %v", value(c.tracks[0].origin))
	}
}

func TestAdjustOriginLocalEarlier(t *testing.T) {
	now := time.Now()
	earlier := now.Add(-time.Second)

	c := &diskConn{
		originLocal: earlier,
		tracks: []*diskTrack{
			{},
		},
	}
	for _, t := range c.tracks {
		t.conn = c
	}
	c.tracks[0].setOrigin(132, now, 100)

	if !c.originLocal.Equal(earlier) {
		t.Errorf("Expected %v, got %v", earlier, c.originLocal)
	}

	if c.originRemote != 0 {
		t.Errorf("Expected 0, got %v", c.originRemote)
	}

	if c.tracks[0].origin != some(32) {
		t.Errorf("Expected 32, got %v", value(c.tracks[0].origin))
	}
}

func TestAdjustOriginLocalLater(t *testing.T) {
	now := time.Now()
	later := now.Add(time.Second)

	c := &diskConn{
		originLocal: later,
		tracks: []*diskTrack{
			{},
		},
	}
	for _, t := range c.tracks {
		t.conn = c
	}
	c.tracks[0].setOrigin(32, now, 100)

	if !c.originLocal.Equal(later) {
		t.Errorf("Expected %v, got %v", later, c.originLocal)
	}

	if c.originRemote != 0 {
		t.Errorf("Expected 0, got %v", c.originRemote)
	}

	if c.tracks[0].origin != some(132) {
		t.Errorf("Expected 132, got %v", value(c.tracks[0].origin))
	}
}

func TestAdjustOriginRemote(t *testing.T) {
	now := time.Now()
	earlier := now.Add(-time.Second)

	c := &diskConn{
		tracks: []*diskTrack{
			{
				remoteNTP: rtptime.TimeToNTP(earlier),
				remoteRTP: 32,
			},
		},
	}
	for _, t := range c.tracks {
		t.conn = c
	}
	c.tracks[0].setOrigin(132, now, 100)

	if !c.originLocal.Equal(now) {
		t.Errorf("Expected %v, got %v", now, c.originLocal)
	}

	d := now.Sub(rtptime.NTPToTime(c.originRemote))
	if d < -time.Millisecond || d > time.Millisecond {
		t.Errorf("Expected %v, got %v (delta %v)",
			rtptime.TimeToNTP(now),
			c.originRemote, d)
	}

	if c.tracks[0].origin != some(132) {
		t.Errorf("Expected 132, got %v", value(c.tracks[0].origin))
	}
}

type pauseTestUp struct {
	id     string
	label  string
	userID string
}

func (u *pauseTestUp) AddLocal(conn.Down) error { return nil }
func (u *pauseTestUp) DelLocal(conn.Down) bool  { return true }
func (u *pauseTestUp) Id() string               { return u.id }
func (u *pauseTestUp) Label() string            { return u.label }
func (u *pauseTestUp) User() (string, string)   { return u.userID, "teacher" }

type pauseTestTrack struct{}

func (*pauseTestTrack) AddLocal(conn.DownTrack) error         { return nil }
func (*pauseTestTrack) DelLocal(conn.DownTrack) bool          { return true }
func (*pauseTestTrack) Kind() webrtc.RTPCodecType             { return webrtc.RTPCodecTypeAudio }
func (*pauseTestTrack) Label() string                         { return "audio" }
func (*pauseTestTrack) GetPacket(uint16, []byte, bool) uint16 { return 0 }
func (*pauseTestTrack) RequestKeyframe() error                { return nil }
func (*pauseTestTrack) Codec() webrtc.RTPCodecCapability {
	return webrtc.RTPCodecCapability{MimeType: "audio/opus", ClockRate: 48000}
}

func newPauseTestClient(t *testing.T) (*Client, *group.Group) {
	t.Helper()
	oldDirectory := Directory
	Directory = t.TempDir()
	oldGroupDirectory := group.Directory
	group.Directory = t.TempDir()
	t.Cleanup(func() {
		Directory = oldDirectory
		group.Directory = oldGroupDirectory
	})
	name := fmt.Sprintf("pause-test-%d", time.Now().UnixNano())
	if err := os.WriteFile(filepath.Join(group.Directory, name+".json"), []byte("{}\n"), 0600); err != nil {
		t.Fatalf("write group description: %v", err)
	}
	g, err := group.Add(name, nil)
	if err != nil {
		t.Fatalf("add group: %v", err)
	}
	t.Cleanup(func() { group.Delete(name) })
	client, err := New(g)
	if err != nil {
		t.Fatalf("new disk client: %v", err)
	}
	t.Cleanup(func() { _ = client.Close() })
	return client, g
}

func pushPauseTestTrack(client *Client, g *group.Group, up *pauseTestUp, replace string) {
	if err := client.PushConn(g, up.id, up, []conn.UpTrack{&pauseTestTrack{}}, replace); err != nil {
		panic(err)
	}
}

func TestEmptyReplacementKeepsExistingRecording(t *testing.T) {
	client, g := newPauseTestClient(t)
	oldUp := &pauseTestUp{id: "old", label: "screenshare", userID: "teacher"}
	pushPauseTestTrack(client, g, oldUp, "")
	newUp := &pauseTestUp{id: "new", label: "screenshare", userID: "teacher"}

	// The first offer can have no RTP tracks yet.  It must not close the
	// healthy old segment or produce the old no-usable-tracks error.
	if err := client.PushConn(g, newUp.id, newUp, nil, oldUp.id); err != nil {
		t.Fatalf("empty replacement push: %v", err)
	}
	client.mu.Lock()
	oldStillThere := client.down[oldUp.id] != nil
	newThere := client.down[newUp.id] != nil
	client.mu.Unlock()
	if !oldStillThere || newThere {
		t.Fatalf("empty replacement closed the old recording: old=%v new=%v", oldStillThere, newThere)
	}

	pushPauseTestTrack(client, g, newUp, oldUp.id)
	client.mu.Lock()
	oldStillThere = client.down[oldUp.id] != nil
	newThere = client.down[newUp.id] != nil
	client.mu.Unlock()
	if oldStillThere || !newThere {
		t.Fatalf("usable replacement did not replace recording: old=%v new=%v", oldStillThere, newThere)
	}
}

func TestEmptyReplacementCloseFinalizesOldRecording(t *testing.T) {
	client, g := newPauseTestClient(t)
	oldUp := &pauseTestUp{id: "old", label: "screenshare", userID: "teacher"}
	newUp := &pauseTestUp{id: "new", label: "screenshare", userID: "teacher"}
	pushPauseTestTrack(client, g, oldUp, "")
	if err := client.PushConn(g, newUp.id, newUp, nil, oldUp.id); err != nil {
		t.Fatalf("empty replacement push: %v", err)
	}
	// Closing the replacement before its first track must still finalize
	// the old segment; the pending replacement id is needed for this close.
	if err := client.PushConn(g, newUp.id, nil, nil, ""); err != nil {
		t.Fatalf("close empty replacement: %v", err)
	}
	client.mu.Lock()
	oldPresent := client.down[oldUp.id] != nil
	client.mu.Unlock()
	if oldPresent {
		t.Fatal("old recording remains open after replacement closes")
	}
	if _, paused := client.PausedRecording("teacher"); !paused {
		t.Fatal("old recording disconnect did not start its pause window")
	}
}

func TestExplicitPauseMarksActiveStream(t *testing.T) {
	client, g := newPauseTestClient(t)
	camera := &pauseTestUp{id: "camera", label: "camera", userID: "teacher"}
	pushPauseTestTrack(client, g, camera, "")
	if err := client.PauseRecording("teacher"); err != nil {
		t.Fatalf("pause recording: %v", err)
	}
	client.mu.Lock()
	present := client.down[camera.id] != nil
	client.mu.Unlock()
	if present {
		t.Fatal("explicit pause left the active stream open")
	}
	if _, paused := client.PausedRecording("teacher"); !paused {
		t.Fatal("explicit pause did not create a pause marker")
	}
}

func TestDisconnectPauseIsPerStreamAndResumes(t *testing.T) {
	client, g := newPauseTestClient(t)
	client.pauseWindow = 40 * time.Millisecond
	camera := &pauseTestUp{id: "camera", label: "camera", userID: "teacher"}
	screen := &pauseTestUp{id: "screen", label: "screenshare", userID: "teacher"}
	pushPauseTestTrack(client, g, camera, "")
	pushPauseTestTrack(client, g, screen, "")

	if err := client.PushConn(g, camera.id, nil, nil, ""); err != nil {
		t.Fatalf("disconnect camera: %v", err)
	}
	client.mu.Lock()
	cameraPresent := client.down[camera.id] != nil
	screenPresent := client.down[screen.id] != nil
	client.mu.Unlock()
	if cameraPresent || !screenPresent {
		t.Fatalf("camera disconnect disturbed another stream: camera=%v screen=%v", cameraPresent, screenPresent)
	}
	if _, paused := client.PausedRecording("teacher"); !paused {
		t.Fatal("camera disconnect did not start the pause window")
	}

	// A new camera offer before the deadline resumes that stream without
	// cancelling an unrelated screenshare pause.
	// The WebSocket id changes on reconnect, while the portal username stays
	// "teacher"; the pause marker must still be found.
	resumedCamera := &pauseTestUp{id: "camera-2", label: "camera", userID: "new-websocket-id"}
	pushPauseTestTrack(client, g, resumedCamera, "")
	client.mu.Lock()
	_, cameraPaused := client.paused[pauseKey(recordingConnection{owner: "teacher", label: "camera"})]
	client.mu.Unlock()
	if cameraPaused {
		t.Fatal("camera pause timer was not cancelled on resume")
	}

	// Let the second camera disconnect expire.  The recording segment was
	// already finalized, and the marker must not remain forever.
	if err := client.PushConn(g, resumedCamera.id, nil, nil, ""); err != nil {
		t.Fatalf("second camera disconnect: %v", err)
	}
	time.Sleep(80 * time.Millisecond)
	client.mu.Lock()
	_, cameraPaused = client.paused[pauseKey(recordingConnection{owner: "teacher", label: "camera"})]
	client.mu.Unlock()
	if cameraPaused {
		t.Fatal("pause window did not expire")
	}
}

func TestLastOperatorPauseWindowFinalizesRecording(t *testing.T) {
	client, g := newPauseTestClient(t)
	client.pauseWindow = 40 * time.Millisecond
	if _, err := group.AddClient(g.Name(), client, group.ClientCredentials{System: true}); err != nil {
		t.Fatalf("add recording client: %v", err)
	}
	operator := []string{"op", "record"}
	if err := client.PushClient(g.Name(), "add", "teacher", "teacher", operator, nil); err != nil {
		t.Fatalf("operator add: %v", err)
	}
	if err := client.PushClient(g.Name(), "delete", "teacher", "teacher", nil, nil); err != nil {
		t.Fatalf("operator delete: %v", err)
	}
	client.mu.Lock()
	armed := client.groupPauseTimer != nil
	client.mu.Unlock()
	if !armed {
		t.Fatal("last operator disconnect did not arm the pause window")
	}

	// Returning before the deadline cancels finalization.
	if err := client.PushClient(g.Name(), "add", "teacher-2", "teacher", operator, nil); err != nil {
		t.Fatalf("operator rejoin: %v", err)
	}
	client.mu.Lock()
	armed = client.groupPauseTimer != nil
	client.mu.Unlock()
	if armed {
		t.Fatal("operator rejoin did not cancel the pause timer")
	}

	// Let the next last-operator disconnect expire.  Finalization removes
	// the system client and closes its root, making raw tracks renderable.
	if err := client.PushClient(g.Name(), "delete", "teacher-2", "teacher", nil, nil); err != nil {
		t.Fatalf("final operator delete: %v", err)
	}
	time.Sleep(90 * time.Millisecond)
	client.mu.Lock()
	closed := client.closed
	client.mu.Unlock()
	if !closed {
		t.Fatal("recording was not finalized after the pause window")
	}
	if got := g.GetClient(client.Id()); got != nil {
		t.Fatal("RECORDING client remains after finalization")
	}
}

func TestOperatorReconnectWithNewIDAndStop(t *testing.T) {
	client, g := newPauseTestClient(t)
	client.pauseWindow = time.Second
	if _, err := group.AddClient(g.Name(), client, group.ClientCredentials{System: true}); err != nil {
		t.Fatalf("add recording client: %v", err)
	}
	operator := []string{"op", "record"}
	if err := client.PushClient(g.Name(), "add", "old-id", "teacher", operator, nil); err != nil {
		t.Fatalf("old operator add: %v", err)
	}
	if err := client.PushClient(g.Name(), "add", "new-id", "teacher", operator, nil); err != nil {
		t.Fatalf("new operator add: %v", err)
	}
	if err := client.PushClient(g.Name(), "delete", "old-id", "teacher", nil, nil); err != nil {
		t.Fatalf("old operator delete: %v", err)
	}
	client.mu.Lock()
	armed := client.groupPauseTimer != nil
	client.mu.Unlock()
	if armed {
		t.Fatal("old connection delete cancelled the new operator's recording")
	}
	if err := client.PushClient(g.Name(), "delete", "new-id", "teacher", nil, nil); err != nil {
		t.Fatalf("new operator delete: %v", err)
	}
	client.mu.Lock()
	armed = client.groupPauseTimer != nil
	client.mu.Unlock()
	if !armed {
		t.Fatal("last operator delete did not arm the pause window")
	}

	// Class-end control must detach and close the recorder without waiting
	// for the five-minute timer.
	Stop(g)
	deadline := time.Now().Add(time.Second)
	for {
		client.mu.Lock()
		closed := client.closed
		client.mu.Unlock()
		if closed && g.GetClient(client.Id()) == nil {
			return
		}
		if time.Now().After(deadline) {
			t.Fatal("Stop did not finalize the recorder")
		}
		time.Sleep(10 * time.Millisecond)
	}
}

func TestAdjustOriginLocalRemote(t *testing.T) {
	now := time.Now()
	earlier := now.Add(-time.Second)

	c := &diskConn{
		tracks: []*diskTrack{
			{},
		},
	}
	for _, t := range c.tracks {
		t.conn = c
	}
	c.tracks[0].setOrigin(132, now, 100)

	c.tracks[0].setTimeOffset(rtptime.TimeToNTP(earlier), 32, 100)

	c.tracks[0].setOrigin(132, now, 100)

	if !c.originLocal.Equal(now) {
		t.Errorf("Expected %v, got %v", now, c.originLocal)
	}

	d := now.Sub(rtptime.NTPToTime(c.originRemote))
	if d < -time.Millisecond || d > time.Millisecond {
		t.Errorf("Expected %v, got %v (delta %v)",
			rtptime.TimeToNTP(now),
			c.originRemote, d)
	}

	if c.tracks[0].origin != some(132) {
		t.Errorf("Expected 132, got %v", value(c.tracks[0].origin))
	}
}
