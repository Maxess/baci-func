package diskwriter

import (
	crand "crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"log"
	"net"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"time"

	"github.com/at-wat/ebml-go/mkvcore"
	"github.com/at-wat/ebml-go/webm"
	"github.com/pion/rtp"
	"github.com/pion/rtp/codecs"
	"github.com/pion/webrtc/v4/pkg/media"

	"github.com/jech/samplebuilder"

	gcodecs "github.com/jech/galene/codecs"
	"github.com/jech/galene/conn"
	"github.com/jech/galene/group"
	"github.com/jech/galene/rtptime"
	"github.com/jech/galene/unbounded"
)

const (
	audioMaxLate = 32
	videoMaxLate = 256
)

var Directory string

// ErrClientClosed is returned when a recorder has already been finalized.
// Close notifications can race with an explicit unrecord; that race is
// expected and does not represent a new recording failure.
var ErrClientClosed = errors.New("disk client is closed")

// RecordingPauseWindow is the grace period in which a disconnected
// participant can reconnect and continue the same logical recording.
// Each disconnected segment is closed immediately so its WebM/MKV file is
// readable and cannot be corrupted by a later reconnect.  A resumed
// participant starts a new segment; the portal groups segments into one
// lesson render.
const RecordingPauseWindow = 5 * time.Minute

type recordingConnection struct {
	owner string
	label string
}

type pausedRecording struct {
	connection recordingConnection
	pausedAt   time.Time
	timer      *time.Timer
}

func pauseKey(connection recordingConnection) string {
	// WebSocket client IDs change on reconnect; the portal username is
	// stable and is therefore the recording owner key.
	return connection.owner + "\x00" + connection.label
}

type diskOperation struct {
	group         *group.Group
	id            string
	up            conn.Up
	tracks        []conn.UpTrack
	replace       string
	closeRecorder bool
}

type Client struct {
	group *group.Group
	id    string
	root  *os.Root

	// Protocol clients must never wait for a disk flush while handling a
	// WebSocket message or action.  PushConnAsync puts operations on this
	// per-recorder queue; the worker preserves their order while the
	// client's own mutex continues to protect the recording state.
	ops       *unbounded.Channel[diskOperation]
	opsDone   chan struct{}
	opsMu     sync.Mutex
	opsStart  sync.Once
	opsClosed bool

	mu             sync.Mutex
	down           map[string]*diskConn
	paused         map[string]*pausedRecording
	pendingReplace map[string]string
	closed         bool

	// operators maps each recording-capable WebSocket id to its stable
	// portal username.  Multiple connections for one username are counted
	// independently, so a reconnect cannot leave a stale operator behind.
	// If the last operator leaves, a five-minute timer finalizes the complete
	// recording; an operator returning cancels that timer.
	operators       map[string]string
	hadOperator     bool
	groupPauseTimer *time.Timer

	// pauseWindow is a field (rather than a constant use) so tests can use
	// a short grace period without sleeping for five minutes.
	pauseWindow time.Duration
}

func newId() string {
	b := make([]byte, 16)
	crand.Read(b)
	return hex.EncodeToString(b)
}

func New(g *group.Group) (*Client, error) {
	directory := filepath.Join(Directory, g.Name())
	err := os.MkdirAll(directory, 0700)
	if err != nil {
		return nil, err
	}

	root, err := os.OpenRoot(directory)
	if err != nil {
		return nil, err
	}

	return &Client{
		group: g, id: newId(), root: root,
		ops:            unbounded.New[diskOperation](),
		opsDone:        make(chan struct{}),
		paused:         make(map[string]*pausedRecording),
		pendingReplace: make(map[string]string),
		operators:      make(map[string]string),
		pauseWindow:    RecordingPauseWindow,
	}, nil
}

func (client *Client) startOperations() {
	client.opsStart.Do(func() {
		go client.runOperations()
	})
}

func (client *Client) stopOperations() {
	client.opsMu.Lock()
	defer client.opsMu.Unlock()
	if client.opsClosed {
		return
	}
	client.opsClosed = true
	close(client.opsDone)
}

// PushConnAsync queues a connection update without waiting for file I/O.
// The queue is per recorder, so updates from different protocol clients
// cannot overtake one another inside this recorder.
func (client *Client) PushConnAsync(g *group.Group, id string, up conn.Up, tracks []conn.UpTrack, replace string) error {
	client.opsMu.Lock()
	defer client.opsMu.Unlock()
	if client.opsClosed {
		return ErrClientClosed
	}
	client.startOperations()
	client.ops.Put(diskOperation{
		group: g, id: id, up: up,
		tracks: append([]conn.UpTrack(nil), tracks...), replace: replace,
	})
	return nil
}

// CloseAsync queues finalization behind earlier connection updates.  It
// returns immediately so an unrecord request can detach the RECORDING
// client and confirm the browser without waiting for the file flush.
func (client *Client) CloseAsync() error {
	client.opsMu.Lock()
	defer client.opsMu.Unlock()
	if client.opsClosed {
		return nil
	}
	client.startOperations()
	client.ops.Put(diskOperation{closeRecorder: true})
	return nil
}

func (client *Client) runOperations() {
	for {
		select {
		case <-client.ops.Ch:
			for _, operation := range client.ops.Get() {
				if operation.closeRecorder {
					if err := client.Close(); err != nil {
						log.Printf("Disk writer close: %v", err)
					}
					return
				}
				err := client.PushConn(operation.group, operation.id, operation.up,
					operation.tracks, operation.replace)
				if err != nil && !errors.Is(err, ErrClientClosed) {
					log.Printf("PushConn: %v", err)
				}
			}
		case <-client.opsDone:
			return
		}
	}
}

func (client *Client) Group() *group.Group {
	return client.group
}

func (client *Client) Id() string {
	return client.id
}

func (client *Client) Username() string {
	return "RECORDING"
}

func (client *Client) Init(string, []string) {
	return
}

func (client *Client) Permissions() []string {
	return []string{"system"}
}

func (client *Client) Data() map[string]interface{} {
	return nil
}

func hasRecordingPermission(perms []string) bool {
	for _, permission := range perms {
		if permission == "op" || permission == "record" {
			return true
		}
	}
	return false
}

func hasSystemPermission(perms []string) bool {
	for _, permission := range perms {
		if permission == "system" {
			return true
		}
	}
	return false
}

func (client *Client) PushClient(groupName, kind, id, username string, perms []string, data map[string]interface{}) error {
	if id == client.id || hasSystemPermission(perms) {
		return nil
	}
	client.mu.Lock()
	defer client.mu.Unlock()
	if client.closed {
		return nil
	}
	if client.operators == nil {
		client.operators = make(map[string]string)
	}
	if kind == "delete" {
		delete(client.operators, id)
	} else if hasRecordingPermission(perms) {
		// Replace any previous state for this id before adding it.  This
		// also handles a permission change without double-counting it.
		// The id fallback keeps the group timer safe for non-portal clients
		// that do not supply a username.
		owner := username
		if owner == "" {
			owner = id
		}
		if owner != "" {
			client.operators[id] = owner
			client.hadOperator = true
		} else {
			delete(client.operators, id)
		}
	} else {
		delete(client.operators, id)
	}
	client.updateGroupPauseLocked()
	return nil
}

func (client *Client) hasOperatorsLocked() bool {
	for _, username := range client.operators {
		if username != "" {
			return true
		}
	}
	return false
}

// updateGroupPauseLocked arms one timer when the last operator leaves.
// Student add/delete/change events do not postpone the five-minute window.
// client.mu must be held by the caller.
func (client *Client) updateGroupPauseLocked() {
	if client.closed || !client.hadOperator || client.hasOperatorsLocked() {
		if client.groupPauseTimer != nil {
			client.groupPauseTimer.Stop()
			client.groupPauseTimer = nil
		}
		return
	}
	if client.groupPauseTimer != nil {
		return
	}
	window := client.pauseWindow
	if window <= 0 {
		window = RecordingPauseWindow
	}
	client.groupPauseTimer = time.AfterFunc(window, client.finalizeGroupRecording)
}

func (client *Client) finalizeGroupRecording() {
	client.mu.Lock()
	if client.closed || !client.hadOperator || client.hasOperatorsLocked() {
		client.groupPauseTimer = nil
		client.mu.Unlock()
		return
	}
	client.groupPauseTimer = nil
	// Close while still holding client.mu so a simultaneous operator join
	// cannot cancel the timer after the check and then be finalized anyway.
	// DelClient is deliberately done after the lock is released; it
	// notifies the other group clients.
	err := client.closeLocked()
	client.mu.Unlock()
	group.DelClient(client)
	if err != nil {
		log.Printf("Finalize class recording: %v", err)
	}
}

func (client *Client) RequestConns(target group.Client, g *group.Group, id string) error {
	return nil
}

// closeLocked closes the recorder and all of its resources.  client.mu
// must be held by the caller.  Keeping the state transition here lets the
// timer finalizer atomically reject a concurrent operator rejoin.
func (client *Client) closeLocked() error {
	if client.closed {
		return nil
	}
	client.closed = true
	client.stopOperations()
	if client.groupPauseTimer != nil {
		client.groupPauseTimer.Stop()
		client.groupPauseTimer = nil
	}
	for _, paused := range client.paused {
		if paused.timer != nil {
			paused.timer.Stop()
		}
	}
	client.paused = nil
	client.pendingReplace = nil
	for _, down := range client.down {
		down.Close()
	}
	client.down = nil
	client.root.Close()
	return nil
}

func (client *Client) Close() error {
	client.mu.Lock()
	defer client.mu.Unlock()
	return client.closeLocked()
}

// pauseConnectionLocked remembers one camera/screen connection's grace
// period.  It does not touch any other connection belonging to the user:
// stopping a screenshare must not stop the teacher's camera recording.
// client.mu must be held by the caller.
func (client *Client) pauseConnectionLocked(connection recordingConnection) {
	if connection.owner == "" || client.closed {
		return
	}
	// A delayed close event from the old WebSocket must not pause a
	// replacement that has already started recording with the same owner
	// and label.
	for _, active := range client.down {
		if active != nil && active.owner == connection.owner &&
			active.label == connection.label {
			return
		}
	}
	if client.paused == nil {
		client.paused = make(map[string]*pausedRecording)
	}
	key := pauseKey(connection)
	if _, exists := client.paused[key]; exists {
		return
	}
	paused := &pausedRecording{connection: connection, pausedAt: time.Now()}
	client.paused[key] = paused
	window := client.pauseWindow
	if window <= 0 {
		window = RecordingPauseWindow
	}
	paused.timer = time.AfterFunc(window, func() {
		client.mu.Lock()
		defer client.mu.Unlock()
		// A reconnect may have replaced this timer while it was due.
		if client.paused[key] == paused {
			delete(client.paused, key)
		}
	})
}

// pauseRecordingLocked is the explicit, whole-user pause operation.  The
// automatic disconnect path uses pauseConnectionLocked instead, so closing
// one stream cannot finalize another healthy stream.
// client.mu must be held by the caller.
func (client *Client) pauseRecordingLocked(owner string) {
	if owner == "" || client.closed {
		return
	}
	found := false
	var paused []recordingConnection
	for id, down := range client.down {
		if down.owner == owner {
			found = true
			delete(client.down, id)
			// Close flushes buffered packets and finalizes the file.  An
			// open WebM file is not a safe rendering input after an abrupt
			// disconnect.
			down.Close()
			paused = append(paused, recordingConnection{
				owner: down.owner, label: down.label,
			})
		}
	}
	// Mark pauses only after removing the active entries.  Otherwise the
	// stale-close guard in pauseConnectionLocked sees the entry being
	// paused and incorrectly suppresses it.
	for _, connection := range paused {
		client.pauseConnectionLocked(connection)
	}
	if !found {
		// Keep an explicit pause meaningful even when the user currently
		// has no upstream; resume-record can then cancel it idempotently.
		client.pauseConnectionLocked(recordingConnection{owner: owner})
	}
}

// PauseRecording pauses one participant without stopping the class's
// recorder.  It is used both for network disconnects and for an explicit
// teacher pause request.  owner is the stable portal username.
func (client *Client) PauseRecording(owner string) error {
	client.mu.Lock()
	defer client.mu.Unlock()
	if client.closed {
		return ErrClientClosed
	}
	client.pauseRecordingLocked(owner)
	return nil
}

// resumeConnectionLocked cancels one stream's grace timer.  The next
// PushConn with usable tracks creates the resumed segment.
// client.mu must be held by the caller.
func (client *Client) resumeConnectionLocked(connection recordingConnection) bool {
	resumed := false
	keys := []string{pauseKey(connection)}
	if connection.label != "" {
		// A whole-user pause made while there were no active streams has
		// an empty label.  A new offer is also a valid resume for it.
		keys = append(keys, pauseKey(recordingConnection{owner: connection.owner}))
	}
	for _, key := range keys {
		paused := client.paused[key]
		if paused == nil {
			continue
		}
		if paused.timer != nil {
			paused.timer.Stop()
		}
		delete(client.paused, key)
		resumed = true
	}
	return resumed
}

// resumeRecordingLocked cancels all of a user's grace timers when the
// whole WebSocket connection returns.
// client.mu must be held by the caller.
func (client *Client) resumeRecordingLocked(owner string) bool {
	resumed := false
	for key, paused := range client.paused {
		if paused.connection.owner != owner {
			continue
		}
		if paused.timer != nil {
			paused.timer.Stop()
		}
		delete(client.paused, key)
		resumed = true
	}
	return resumed
}

// ResumeRecording marks a participant as present again.  It is idempotent:
// a reconnect can race with the automatic resume in PushConn.
func (client *Client) ResumeRecording(owner string) error {
	client.mu.Lock()
	defer client.mu.Unlock()
	if client.closed {
		return ErrClientClosed
	}
	client.resumeRecordingLocked(owner)
	return nil
}

// PausedRecording returns the earliest current grace period for a user.
// It is useful to monitoring and to tests; an empty result means not paused.
func (client *Client) PausedRecording(owner string) (time.Time, bool) {
	client.mu.Lock()
	defer client.mu.Unlock()
	var earliest time.Time
	for _, paused := range client.paused {
		if paused.connection.owner == owner &&
			(earliest.IsZero() || paused.pausedAt.Before(earliest)) {
			earliest = paused.pausedAt
		}
	}
	return earliest, !earliest.IsZero()
}

// Stop finalizes every recorder in g.  It is used when the portal ends a
// class for everyone: detaching first tells browsers that recording ended,
// while queueing the close keeps the HTTP request responsive during a
// large final flush.  The portal's closed-class scanner retries until the
// resulting files are stable.
func Stop(g *group.Group) {
	if g == nil {
		return
	}
	for _, c := range g.GetClients(nil) {
		disk, ok := c.(*Client)
		if !ok || g.GetClient(disk.Id()) != disk {
			continue
		}
		group.DelClient(disk)
		if err := disk.CloseAsync(); err != nil {
			log.Printf("Disk writer close: %v", err)
		}
	}
}

func (client *Client) Kick(id string, user *string, message string) error {
	err := client.Close()
	group.DelClient(client)
	return err
}

func (client *Client) Addr() net.Addr {
	return nil
}

func (client *Client) Joined(group, kind string) error {
	return nil
}

func hasUsableDiskTrack(tracks []conn.UpTrack) bool {
	for _, track := range tracks {
		if track == nil {
			continue
		}
		codec := track.Codec().MimeType
		if strings.EqualFold(codec, "audio/opus") ||
			strings.EqualFold(codec, "video/vp8") ||
			strings.EqualFold(codec, "video/vp9") ||
			strings.EqualFold(codec, "video/h264") {
			return true
		}
	}
	return false
}

// hasCompleteClassRecordingTracks reports whether a classrecording snapshot
// contains both parts of the browser master.  OnTrack notifications can
// arrive separately, so a video-only first snapshot is not a complete class
// recording and must not be finalized as one.
func hasCompleteClassRecordingTracks(tracks []conn.UpTrack) bool {
	var audio, video bool
	for _, track := range tracks {
		if track == nil {
			continue
		}
		codec := track.Codec().MimeType
		if strings.EqualFold(codec, "audio/opus") {
			audio = true
		}
		if strings.EqualFold(codec, "video/vp8") ||
			strings.EqualFold(codec, "video/vp9") ||
			strings.EqualFold(codec, "video/h264") {
			video = true
		}
	}
	return audio && video
}

func hasRequiredDiskTracks(up conn.Up, tracks []conn.UpTrack) bool {
	if !hasUsableDiskTrack(tracks) {
		return false
	}
	// The compositor always creates an audio and a video track.  Waiting for
	// both prevents a transient OnTrack snapshot from creating a video-only
	// segment which would later make the whole class render fail.
	return up == nil || up.Label() != "classrecording" ||
		hasCompleteClassRecordingTracks(tracks)
}

func (client *Client) PushConn(g *group.Group, id string, up conn.Up, tracks []conn.UpTrack, replace string) error {
	if client.group != g {
		return nil
	}

	client.mu.Lock()
	defer client.mu.Unlock()

	if client.closed {
		return ErrClientClosed
	}

	pendingKey := id
	if up != nil {
		pendingKey = up.Id()
	}
	if replace == "" {
		// The replacement id is also needed when the new upstream closes
		// before any usable track arrives.
		replace = client.pendingReplace[pendingKey]
	}

	// An offer can be negotiated before its first RTP track arrives.  Do
	// not tear down the previous recording (or emit a spurious error) for
	// that transient empty/unsupported push; the next track notification
	// will retry.  classrecording additionally waits for both audio and
	// video because its browser master must always contain both.  A close
	// notification (up == nil) is different and must still finalize the old
	// segment.
	if up != nil && !hasRequiredDiskTracks(up, tracks) {
		if replace != "" {
			if client.pendingReplace == nil {
				client.pendingReplace = make(map[string]string)
			}
			client.pendingReplace[pendingKey] = replace
		}
		return nil
	}
	if replace != "" {
		delete(client.pendingReplace, pendingKey)
	}

	// Close replaced/old connections while holding the client lock, just
	// as before.  Remember users only for a real disconnect (up == nil);
	// an intentional stream replacement must not start a pause window.
	disconnectedConnections := make([]recordingConnection, 0, 2)
	closeDown := func(connectionID string) {
		down := client.down[connectionID]
		if down == nil {
			return
		}
		delete(client.down, connectionID)
		if up == nil {
			disconnectedConnections = append(disconnectedConnections, recordingConnection{
				owner: down.owner, label: down.label,
			})
		}
		down.Close()
	}
	if replace != "" {
		if client.down[replace] != nil {
			closeDown(replace)
		} else {
			log.Printf("Disk writer: replacing unknown connection")
		}
	}
	closeDown(id)

	if up == nil {
		for _, connection := range disconnectedConnections {
			client.pauseConnectionLocked(connection)
		}
		return nil
	}

	userID, username := up.User()
	owner := username
	if owner == "" {
		owner = userID
	}
	client.resumeConnectionLocked(recordingConnection{
		owner: owner, label: up.Label(),
	})
	if client.down == nil {
		client.down = make(map[string]*diskConn)
	}

	down, err := newDiskConn(client, up, tracks)
	if err != nil {
		g.WallOps("Write to disk: " + err.Error())
		return err
	}

	client.down[up.Id()] = down
	return nil
}

type diskConn struct {
	client   *Client
	owner    string
	username string
	label    string
	hasVideo bool

	mu            sync.Mutex
	file          *os.File
	remote        conn.Up
	tracks        []*diskTrack
	width, height uint32
	lastWarning   time.Time
	originLocal   time.Time
	originRemote  uint64
}

// called locked
func (conn *diskConn) warn(message string) {
	now := time.Now()
	if now.Sub(conn.lastWarning) < 10*time.Second {
		return
	}
	log.Println(message)
	conn.client.group.WallOps(message)
	conn.lastWarning = now
}

// called locked
func (conn *diskConn) open(extension string) error {
	if conn.file != nil {
		return errors.New("already open")
	}

	file, err := openDiskFileLabel(conn.client.root, conn.username, conn.label, extension)
	if err != nil {
		return err
	}

	conn.file = file
	return nil
}

// called locked
func (conn *diskConn) close() []*diskTrack {
	conn.originLocal = time.Time{}
	conn.originRemote = 0

	tracks := make([]*diskTrack, 0, len(conn.tracks))
	for _, t := range conn.tracks {
		t.writeBuffered(true)
		if t.writer != nil {
			t.writer.Close()
			t.writer = nil
		}
		t.origin = none
		tracks = append(tracks, t)
	}
	conn.file = nil
	return tracks
}

func (conn *diskConn) Close() error {
	conn.remote.DelLocal(conn)

	conn.mu.Lock()
	tracks := conn.close()
	conn.mu.Unlock()

	for _, t := range tracks {
		t.remote.DelLocal(t)
	}
	return nil
}

var replacer = strings.NewReplacer(
	"/", "-slash-",
	"\\", "-backslash-",
)

// sanitise sanitises a string so it can be safely used in a filename
// It does not need to be injective, since we check for filename collisions.
func sanitise(s string) string {
	return replacer.Replace(s)
}

func openDiskFile(root *os.Root, username, extension string) (*os.File, error) {
	return openDiskFileLabel(root, username, "", extension)
}

// openDiskFileLabel keeps the stream label in the filename.  Galene already
// carries labels such as camera, screenshare and classrecording on upstream
// connections; without this suffix the portal cannot distinguish a composed
// class recording from an ordinary camera or screen segment after a
// reconnect.  The @ separator is deliberately outside the username/counter
// grammar used by existing portal recordings, so old filenames remain valid.
func openDiskFileLabel(root *os.Root, username, label, extension string) (*os.File, error) {
	filenameFormat := "2006-01-02T15:04:05.000"
	if runtime.GOOS == "windows" {
		filenameFormat = "2006-01-02T15-04-05-000"
	}

	filename := time.Now().Format(filenameFormat)
	if username != "" {
		filename = filename + "-" + sanitise(username)
	}
	label = sanitise(label)
	// Labels are protocol identifiers, not user-supplied path components.
	// Keep the suffix conservative even if a third-party client sends an
	// unusual label.
	label = strings.Map(func(r rune) rune {
		if (r >= 'a' && r <= 'z') || (r >= 'A' && r <= 'Z') ||
			(r >= '0' && r <= '9') || r == '-' || r == '_' {
			return r
		}
		return '-'
	}, label)
	for counter := 0; counter < 100; counter++ {
		var fn string
		suffix := ""
		if counter > 0 {
			suffix = fmt.Sprintf("-%02d", counter)
		}
		if label != "" {
			fn = fmt.Sprintf("%v%v@%v.%v", filename, suffix, label, extension)
		} else if counter == 0 {
			fn = fmt.Sprintf("%v.%v", filename, extension)
		} else {
			fn = fmt.Sprintf("%v%v.%v", filename, suffix, extension)
		}

		f, err := root.OpenFile(
			fn, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600,
		)
		if err == nil {
			return f, nil
		} else if !errors.Is(err, os.ErrExist) {
			return nil, err
		}
	}
	return nil, errors.New("couldn't create file")
}

type maybeUint32 uint64

const none maybeUint32 = 0

func some(value uint32) maybeUint32 {
	return maybeUint32(uint64(1<<32) | uint64(value))
}

func valid(m maybeUint32) bool {
	return (m & (1 << 32)) != 0
}

func value(m maybeUint32) uint32 {
	return uint32(m)
}

type diskTrack struct {
	remote conn.UpTrack
	conn   *diskConn

	writer    mkvcore.BlockWriteCloser
	builder   *samplebuilder.SampleBuilder
	lastSeqno maybeUint32

	origin maybeUint32

	remoteNTP uint64
	remoteRTP uint32

	kfRequested time.Time
	lastKf      time.Time
	savedKf     *rtp.Packet
}

func newDiskConn(client *Client, up conn.Up, remoteTracks []conn.UpTrack) (*diskConn, error) {
	var audio, video conn.UpTrack

	for _, remote := range remoteTracks {
		if remote == nil {
			continue
		}
		codec := remote.Codec().MimeType
		if strings.EqualFold(codec, "audio/opus") {
			if audio == nil {
				audio = remote
			} else {
				client.group.WallOps("Multiple audio tracks, recording just one")
			}
		} else if strings.EqualFold(codec, "video/vp8") ||
			strings.EqualFold(codec, "video/vp9") ||
			strings.EqualFold(codec, "video/h264") {
			if video == nil || video.Label() == "l" {
				video = remote
			} else if remote.Label() != "l" {
				client.group.WallOps("Multiple video tracks, recording just one")
			}
		} else {
			client.group.WallOps("Unknown codec, " + codec + ", not recording")
		}
	}

	if video == nil && audio == nil {
		return nil, errors.New("no usable tracks found")
	}

	tracks := make([]conn.UpTrack, 0, 2)
	if audio != nil {
		tracks = append(tracks, audio)
	}
	if video != nil {
		tracks = append(tracks, video)
	}

	userID, username := up.User()
	owner := username
	if owner == "" {
		owner = userID
	}
	conn := diskConn{
		client:   client,
		owner:    owner,
		username: username,
		label:    up.Label(),
		tracks:   make([]*diskTrack, 0, len(tracks)),
		remote:   up,
	}

	for _, remote := range tracks {
		var builder *samplebuilder.SampleBuilder
		codec := remote.Codec()
		if strings.EqualFold(codec.MimeType, "audio/opus") {
			builder = samplebuilder.New(
				audioMaxLate,
				&codecs.OpusPacket{}, codec.ClockRate,
			)
		} else if strings.EqualFold(codec.MimeType, "video/vp8") {
			builder = samplebuilder.New(
				videoMaxLate,
				&codecs.VP8Packet{}, codec.ClockRate,
			)
			conn.hasVideo = true
		} else if strings.EqualFold(codec.MimeType, "video/vp9") {
			builder = samplebuilder.New(
				videoMaxLate, &codecs.VP9Packet{},
				codec.ClockRate,
			)
			conn.hasVideo = true
		} else if strings.EqualFold(codec.MimeType, "video/h264") {
			builder = samplebuilder.New(
				videoMaxLate, &codecs.H264Packet{},
				codec.ClockRate,
			)
			conn.hasVideo = true
		} else {
			// this shouldn't happen
			return nil, errors.New(
				"cannot record codec " + codec.MimeType,
			)
		}
		track := &diskTrack{
			remote:  remote,
			builder: builder,
			conn:    &conn,
		}
		conn.tracks = append(conn.tracks, track)
	}

	// Only do this after all tracks have been added to conn, to avoid
	// racing on hasVideo.
	for _, t := range conn.tracks {
		err := t.remote.AddLocal(t)
		if err != nil {
			log.Printf("Couldn't add disk track: %v", err)
			conn.warn("Couldn't add disk track: " + err.Error())
		}
	}
	err := up.AddLocal(&conn)
	if err != nil {
		return nil, err
	}

	return &conn, nil
}

func (t *diskTrack) SetCname(string) {
}

func (t *diskTrack) Write(buf []byte) (int, error) {
	t.conn.mu.Lock()
	defer t.conn.mu.Unlock()

	if t.builder == nil {
		return 0, nil
	}

	// samplebuilder retains packets
	data := make([]byte, len(buf))
	copy(data, buf)
	p := new(rtp.Packet)
	err := p.Unmarshal(data)
	if err != nil {
		log.Printf("Diskwriter: %v", err)
		return 0, nil
	}

	if valid(t.lastSeqno) {
		lastSeqno := uint16(value(t.lastSeqno))
		if ((p.SequenceNumber - lastSeqno) & 0x8000) == 0 {
			// jump forward
			count := p.SequenceNumber - lastSeqno
			if count < 256 {
				for i := uint16(1); i < count; i++ {
					fetch(t, lastSeqno+i)
				}
			} else {
				requestKeyframe(t)
			}
			t.lastSeqno = some(uint32(p.SequenceNumber))
		} else {
			// jump backward
			count := lastSeqno - p.SequenceNumber
			if count >= 512 {
				t.lastSeqno = none
				requestKeyframe(t)
			}
		}
	} else {
		t.lastSeqno = some(uint32(p.SequenceNumber))
	}

	err = t.writeRTP(p)
	if err != nil {
		return 0, err
	}
	return len(buf), nil
}

func fetch(t *diskTrack, seqno uint16) {
	// since the samplebuilder retains packets, use a fresh buffer
	buf := make([]byte, 1504)
	n := t.remote.GetPacket(seqno, buf, false)
	if n == 0 {
		return
	}
	p := new(rtp.Packet)
	err := p.Unmarshal(buf[:n])
	if err != nil {
		return
	}
	t.writeRTP(p)
}

func requestKeyframe(t *diskTrack) {
	now := time.Now()
	if now.Sub(t.kfRequested) > 500*time.Millisecond {
		t.remote.RequestKeyframe()
		t.kfRequested = now
	}
}

// writeRTP writes the packet without fetching lost packets
// Called locked.
func (t *diskTrack) writeRTP(p *rtp.Packet) error {
	codec := t.remote.Codec().MimeType
	if len(codec) > 6 && strings.EqualFold(codec[:6], "video/") {
		kf, _ := gcodecs.Keyframe(codec, p)
		if kf {
			t.savedKf = p
			t.lastKf = time.Now()
			if !valid(t.origin) {
				t.setOrigin(
					p.Timestamp, time.Now(),
					t.remote.Codec().ClockRate,
				)
			}
		} else if time.Since(t.lastKf) > 4*time.Second {
			requestKeyframe(t)
		}
	}

	if !valid(t.origin) {
		if !t.conn.hasVideo || !t.conn.originLocal.Equal(time.Time{}) {
			t.setOrigin(
				p.Timestamp, time.Now(),
				t.remote.Codec().ClockRate,
			)
		}
	}

	t.builder.Push(p)

	return t.writeBuffered(false)
}

// writeBuffered writes buffered samples to disk.  If force is true, then
// samples will be flushed even if they are preceded by incomplete
// samples.
func (t *diskTrack) writeBuffered(force bool) error {
	codec := t.remote.Codec().MimeType

	for {
		var sample *media.Sample
		var ts uint32
		if !force {
			sample, ts = t.builder.PopWithTimestamp()
		} else {
			sample, ts = t.builder.ForcePopWithTimestamp()
		}
		if sample == nil {
			return nil
		}

		if valid(t.origin) && int32(ts-value(t.origin)) < 0 {
			if value(t.origin)-ts < 0x10000 {
				// late packet before origin, drop
				continue
			}
			// we've gone around 2^31 timestamps, force
			// creating a new file to avoid wraparound
			t.conn.close()
		}

		var keyframe bool
		if len(codec) > 6 && strings.EqualFold(codec[:6], "video/") {
			if t.savedKf == nil {
				keyframe = false
			} else {
				keyframe = (ts == t.savedKf.Timestamp)
			}

			if keyframe {
				w, h := gcodecs.KeyframeDimensions(
					codec, t.savedKf,
				)
				err := t.conn.initWriter(w, h, t, ts)
				if err != nil {
					t.conn.warn(
						"Write to disk " + err.Error(),
					)
					return err
				}
			}
		} else {
			keyframe = true
			if t.writer == nil {
				if !t.conn.hasVideo {
					err := t.conn.initWriter(0, 0, t, ts)
					if err != nil {
						t.conn.warn(
							"Write to disk " +
								err.Error(),
						)
						return err
					}
				}
			}
		}

		if t.writer == nil {
			continue
		}

		if !valid(t.origin) {
			log.Println("Invalid origin")
			return nil
		}

		tm := (ts - value(t.origin)) /
			(t.remote.Codec().ClockRate / 1000)
		_, err := t.writer.Write(keyframe, int64(tm), sample.Data)
		if err != nil {
			return err
		}
	}
}

// setOrigin sets the origin of track t after receiving a packet with
// timestamp ts at local time now.
// called locked
func (t *diskTrack) setOrigin(ts uint32, now time.Time, clockrate uint32) {
	sub := func(a, b uint32, hz uint32) time.Duration {
		return rtptime.ToDuration(int64(int32(a-b)), hz)
	}

	if t.conn.originLocal.Equal(time.Time{}) {
		t.origin = some(ts)
		t.conn.originLocal = now
		if t.remoteNTP != 0 {
			remote := rtptime.NTPToTime(t.remoteNTP).Add(
				sub(ts, t.remoteRTP, clockrate),
			)
			t.conn.originRemote = rtptime.TimeToNTP(remote)
		} else {
			t.conn.originRemote = 0
		}
	} else if t.conn.originRemote != 0 && t.remoteNTP != 0 {
		remote := rtptime.NTPToTime(t.remoteNTP).Add(
			sub(ts, t.remoteRTP, clockrate),
		)
		origin := rtptime.NTPToTime(t.conn.originRemote)
		delta := rtptime.FromDuration(remote.Sub(origin), clockrate)
		t.origin = some(ts - uint32(delta))
	} else {
		d := now.Sub(t.conn.originLocal)
		delta := rtptime.FromDuration(d, clockrate)
		t.origin = some(ts - uint32(delta))
		if t.remoteNTP != 0 {
			remote := rtptime.NTPToTime(t.remoteNTP).Add(
				sub(ts, t.remoteRTP, clockrate),
			)
			t.conn.originRemote = rtptime.TimeToNTP(
				remote.Add(-d),
			)
		}
	}
}

// SetTimeOffset adjusts the origin of track t given remote sync information.
func (t *diskTrack) SetTimeOffset(ntp uint64, rtp uint32) {
	t.conn.mu.Lock()
	defer t.conn.mu.Unlock()
	t.setTimeOffset(ntp, rtp, t.remote.Codec().ClockRate)
}

// called locked
func (t *diskTrack) setTimeOffset(ntp uint64, rtp uint32, clockrate uint32) {
	if valid(t.origin) {
		local := rtptime.ToDuration(
			int64(int32(rtp-value(t.origin))), clockrate,
		)
		if t.conn.originRemote == 0 {
			t.conn.originRemote =
				rtptime.TimeToNTP(
					rtptime.NTPToTime(ntp).Add(-local))
		} else {
			remote := rtptime.NTPToTime(ntp).Sub(
				rtptime.NTPToTime(t.conn.originRemote))
			delta := rtptime.FromDuration(remote-local, clockrate)
			t.origin = some(value(t.origin) - uint32(delta))
		}
	}

	t.remoteNTP = ntp
	t.remoteRTP = rtp
}

// adjustOrigin adjusts all origin-related fields of all tracks so that
// the origin of track t is equal to ts.
// Called locked.
func (t *diskTrack) adjustOrigin(ts uint32) {
	if !valid(t.origin) || value(t.origin) == ts {
		return
	}

	offset := rtptime.ToDuration(
		int64(int32(ts-value(t.origin))), t.remote.Codec().ClockRate,
	)

	if !t.conn.originLocal.Equal(time.Time{}) {
		t.conn.originLocal = t.conn.originLocal.Add(offset)
	}
	if t.conn.originRemote != 0 {
		t.conn.originRemote =
			rtptime.TimeToNTP(
				rtptime.NTPToTime(
					t.conn.originRemote,
				).Add(offset),
			)
	}

	for _, tt := range t.conn.tracks {
		if valid(tt.origin) {
			tt.origin = some(value(tt.origin) +
				uint32(rtptime.FromDuration(
					offset,
					tt.remote.Codec().ClockRate,
				)),
			)
		}
	}
}

// called locked
func (conn *diskConn) initWriter(width, height uint32, track *diskTrack, ts uint32) error {
	if conn.file != nil {
		if width == conn.width && height == conn.height {
			return nil
		} else {
			conn.close()
		}
	}

	isWebm := true
	var desc []mkvcore.TrackDescription
	for i, t := range conn.tracks {
		var entry webm.TrackEntry
		codec := t.remote.Codec()
		if strings.EqualFold(codec.MimeType, "audio/opus") {
			entry = webm.TrackEntry{
				Name:        "Audio",
				TrackNumber: uint64(i + 1),
				CodecID:     "A_OPUS",
				TrackType:   2,
				Audio: &webm.Audio{
					SamplingFrequency: float64(codec.ClockRate),
					Channels:          uint64(codec.Channels),
				},
			}
		} else if strings.EqualFold(codec.MimeType, "video/vp8") {
			entry = webm.TrackEntry{
				Name:        "Video",
				TrackNumber: uint64(i + 1),
				CodecID:     "V_VP8",
				TrackType:   1,
				Video: &webm.Video{
					PixelWidth:  uint64(width),
					PixelHeight: uint64(height),
				},
			}
		} else if strings.EqualFold(codec.MimeType, "video/vp9") {
			entry = webm.TrackEntry{
				Name:        "Video",
				TrackNumber: uint64(i + 1),
				CodecID:     "V_VP9",
				TrackType:   1,
				Video: &webm.Video{
					PixelWidth:  uint64(width),
					PixelHeight: uint64(height),
				},
			}
		} else if strings.EqualFold(codec.MimeType, "video/h264") {
			entry = webm.TrackEntry{
				Name:        "Video",
				TrackNumber: uint64(i + 1),
				CodecID:     "V_MPEG4/ISO/AVC",
				TrackType:   1,
				Video: &webm.Video{
					PixelWidth:  uint64(width),
					PixelHeight: uint64(height),
				},
			}
			isWebm = false
		} else {
			return errors.New("unknown track type")
		}
		desc = append(desc,
			mkvcore.TrackDescription{
				TrackNumber: uint64(i + 1),
				TrackEntry:  entry,
			},
		)
	}

	extension := "webm"
	header := webm.DefaultEBMLHeader
	if !isWebm {
		extension = "mkv"
		h := *header
		h.DocType = "matroska"
		header = &h
	}

	if track != nil {
		track.adjustOrigin(ts)
	}

	err := conn.open(extension)
	if err != nil {
		return err
	}

	interceptor, err := mkvcore.NewMultiTrackBlockSorter(
		// must be larger than the samplebuilder's MaxLate.
		mkvcore.WithMaxDelayedPackets(videoMaxLate+16),
		mkvcore.WithSortRule(mkvcore.BlockSorterWriteOutdated),
	)
	if err != nil {
		conn.file.Close()
		conn.file = nil
		return err
	}

	ws, err := mkvcore.NewSimpleBlockWriter(
		conn.file, desc,
		mkvcore.WithEBMLHeader(header),
		mkvcore.WithSegmentInfo(webm.DefaultSegmentInfo),
		mkvcore.WithBlockInterceptor(interceptor),
	)
	if err != nil {
		conn.file.Close()
		conn.file = nil
		return err
	}

	if len(ws) != len(conn.tracks) {
		conn.file.Close()
		conn.file = nil
		return errors.New("unexpected number of writers")
	}

	conn.width = width
	conn.height = height

	for i, t := range conn.tracks {
		t.writer = ws[i]
	}
	return nil
}

func (t *diskTrack) GetMaxBitrate() (uint64, int, int) {
	return ^uint64(0), -1, -1
}
