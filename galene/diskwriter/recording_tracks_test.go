package diskwriter

import (
	"testing"

	"github.com/pion/webrtc/v4"

	"github.com/jech/galene/conn"
)

type classRecordingVideoTestTrack struct{}

func (*classRecordingVideoTestTrack) AddLocal(conn.DownTrack) error         { return nil }
func (*classRecordingVideoTestTrack) DelLocal(conn.DownTrack) bool          { return true }
func (*classRecordingVideoTestTrack) Kind() webrtc.RTPCodecType             { return webrtc.RTPCodecTypeVideo }
func (*classRecordingVideoTestTrack) Label() string                         { return "video" }
func (*classRecordingVideoTestTrack) GetPacket(uint16, []byte, bool) uint16 { return 0 }
func (*classRecordingVideoTestTrack) RequestKeyframe() error                { return nil }
func (*classRecordingVideoTestTrack) Codec() webrtc.RTPCodecCapability {
	return webrtc.RTPCodecCapability{MimeType: "video/vp8", ClockRate: 90000}
}

func TestClassRecordingDefersIncompleteTrackSnapshots(t *testing.T) {
	client, g := newPauseTestClient(t)
	up := &pauseTestUp{id: "composite", label: "classrecording", userID: "teacher"}
	video := &classRecordingVideoTestTrack{}

	// OnTrack notifications can arrive separately.  A video-only snapshot
	// must not finalize a video-only classrecording segment.
	if err := client.PushConn(g, up.id, up, []conn.UpTrack{video}, ""); err != nil {
		t.Fatalf("partial class recording push: %v", err)
	}
	client.mu.Lock()
	down := client.down[up.id]
	client.mu.Unlock()
	if down != nil {
		t.Fatal("video-only classrecording snapshot created a recording segment")
	}

	// Audio-only is incomplete for the compositor as well.
	audio := &pauseTestTrack{}
	if err := client.PushConn(g, up.id, up, []conn.UpTrack{audio}, ""); err != nil {
		t.Fatalf("audio-only class recording push: %v", err)
	}
	client.mu.Lock()
	down = client.down[up.id]
	client.mu.Unlock()
	if down != nil {
		t.Fatal("audio-only classrecording snapshot created a recording segment")
	}

	// Once both tracks are present, the complete composite can be recorded.
	if err := client.PushConn(g, up.id, up, []conn.UpTrack{audio, video}, ""); err != nil {
		t.Fatalf("complete class recording push: %v", err)
	}
	client.mu.Lock()
	complete := client.down[up.id]
	client.mu.Unlock()
	if complete == nil {
		t.Fatal("complete classrecording snapshot did not create a recorder")
	}

	// A later partial snapshot is still just track discovery, not a reason
	// to tear down the healthy audio+video recorder.
	if err := client.PushConn(g, up.id, up, []conn.UpTrack{video}, ""); err != nil {
		t.Fatalf("later partial class recording push: %v", err)
	}
	client.mu.Lock()
	after := client.down[up.id]
	client.mu.Unlock()
	if after != complete {
		t.Fatal("partial snapshot replaced the healthy classrecording recorder")
	}
}

func TestCameraVideoOnlySnapshotRemainsRecordable(t *testing.T) {
	client, g := newPauseTestClient(t)
	up := &pauseTestUp{id: "camera", label: "camera", userID: "teacher"}
	video := &classRecordingVideoTestTrack{}
	if err := client.PushConn(g, up.id, up, []conn.UpTrack{video}, ""); err != nil {
		t.Fatalf("camera video-only push: %v", err)
	}
	client.mu.Lock()
	down := client.down[up.id]
	client.mu.Unlock()
	if down == nil {
		t.Fatal("ordinary camera recording was incorrectly required to have audio")
	}
}
