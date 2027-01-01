/* Dependency-free browser-compositor checks (run with Node 22 in CI). */
'use strict';
const assert = require('assert');

let nextId = 0;
class MockTrack {
    constructor(kind) {
        this.kind = kind;
        this.id = kind + '-' + (++nextId);
        this.readyState = 'live';
        this.enabled = true;
    }
    stop() { this.readyState = 'ended'; }
}
class MockStream {
    constructor(tracks) { this.tracks = (tracks || []).slice(); this.id = 'stream-' + (++nextId); }
    getTracks() { return this.tracks; }
    getVideoTracks() { return this.tracks.filter(t => t.kind === 'video'); }
    getAudioTracks() { return this.tracks.filter(t => t.kind === 'audio'); }
    addTrack(track) { this.tracks.push(track); }
}
class MockContext2d {
    fillRect() {} drawImage() {} save() {} restore() {} beginPath() {}
    arc() {} fill() {} strokeRect() {} fillText() {} clearRect() {}
}
class MockElement {
    constructor(tag) {
        this.tagName = tag.toUpperCase(); this.style = {}; this.children = [];
        this.hidden = false; this.offsetParent = {};
    }
    querySelectorAll() { return []; }
    querySelector() { return null; }
    appendChild(child) { this.children.push(child); }
}
class MockCanvas extends MockElement {
    constructor() {
        super('canvas'); this.width = 1280; this.height = 720; this.ctx = new MockContext2d();
    }
    getContext() { return this.ctx; }
    captureStream() { return new MockStream([new MockTrack('video')]); }
}
class MockVideo extends MockElement {
    constructor() {
        super('video'); this.readyState = 4; this.videoWidth = 1280;
        this.videoHeight = 720; this.srcObject = null;
    }
    play() { return Promise.resolve(); }
}
class MockAudioContext {
    constructor() { this.state = 'running'; MockAudioContext.instances.push(this); }
    createMediaStreamDestination() {
        return {stream: new MockStream([new MockTrack('audio')])};
    }
    createMediaStreamSource() { return {connect() {}, disconnect() {}}; }
    createMediaElementSource() { return {connect() {}, disconnect() {}}; }
    resume() { return Promise.resolve(); }
    close() { this.state = 'closed'; return Promise.resolve(); }
}
MockAudioContext.instances = [];

global.window = {AudioContext: MockAudioContext};
global.MediaStream = MockStream;
global.document = {
    createElement(tag) { return tag === 'canvas' ? new MockCanvas() : new MockVideo(); },
    getElementById() { return null; },
};

const compositor = require('../portal/static/recording-composite.js');

function layoutChecks() {
    const sources = [
        {id: 'whiteboard', kind: 'whiteboard', isTeacher: true},
        {id: 'camera:teacher', kind: 'camera', isTeacher: true},
        {id: 'screenshare:teacher', kind: 'screenshare', isTeacher: true},
        {id: 'camera:student', kind: 'camera', isTeacher: false},
    ];
    let plan = compositor.planLayout(sources, null);
    assert.strictEqual(plan.main.id, 'whiteboard');
    assert.strictEqual(plan.large.length, 2);
    assert.strictEqual(plan.cameras.length, 2);
    plan = compositor.planLayout(sources.filter(s => s.kind === 'camera'), 'camera:student');
    assert.strictEqual(plan.main.id, 'camera:student');
    plan = compositor.planLayout(sources, 'camera:student');
    assert.strictEqual(plan.main.id, 'camera:student', 'explicit camera selection wins');
    assert.strictEqual(compositor.planLayout([sources[1]], null).single, true);
}

function controller(autoNegotiate) {
    const board = new MockCanvas();
    const cameraStream = new MockStream([new MockTrack('video'), new MockTrack('audio')]);
    const cameraVideo = new MockVideo();
    cameraVideo.srcObject = cameraStream;
    const tiles = {
        'up:camera': {
            kind: 'camera', username: 'teacher', video: cameraVideo,
            tile: {getAttribute() { return 'teacher'; }},
        },
    };
    const connection = {
        newUpStream() {
            const upstream = {
                label: null,
                pc: {
                    addTransceiver() {
                        if (autoNegotiate) {
                            setImmediate(() => upstream.onnegotiationcompleted &&
                                upstream.onnegotiationcompleted());
                        }
                    },
                    addTrack() {},
                },
                setStream(stream) { this.stream = stream; },
                close() { if (this.onclose) this.onclose(); },
            };
            return upstream;
        },
    };
    const api = {
        sc: () => connection, joined: () => true, canRecord: () => true,
        manager: () => true, username: () => 'teacher', fullName: x => x,
        tiles: () => tiles, myCamera: () => ({stream: cameraStream}), myScreen: () => null,
        whiteboard: () => ({
            canvas: board, background: null, videoLayer: null,
            laserCanvas: null, laser: null,
        }),
        error(message) { throw new Error(message); },
    };
    return compositor.create(api);
}

function sourceGuardChecks() {
    const stream = new MockStream([new MockTrack('video'), new MockTrack('audio')]);
    const video = new MockVideo();
    video.srcObject = stream;
    const compositeVideo = new MockVideo();
    compositeVideo.srcObject = new MockStream([new MockTrack('video')]);
    const api = {
        sc: () => null, joined: () => true, canRecord: () => true, manager: () => true,
        username: () => 'teacher', fullName: x => x,
        myCamera: () => ({stream}), myScreen: () => null,
        tiles: () => ({
            'down:class': {kind: 'classrecording', username: 'other', video: compositeVideo},
        }),
        whiteboard: () => ({canvas: new MockCanvas()}),
        error() {},
    };
    const instance = compositor.create(api);
    let camera = instance.getSources().find(s => s.id === 'camera:teacher');
    assert(camera && camera.available, 'live camera should be collectable');
    assert(!instance.getSources().some(s => s.username === 'other'),
        'classrecording downstream must never become an input source');
    stream.getVideoTracks()[0].readyState = 'ended';
    camera = instance.getSources().find(s => s.id === 'camera:teacher');
    assert(!camera.available, 'an ended old stream must replace its stale available state');
}

async function lifecycleChecks() {
    const instance = controller(true);
    assert.strictEqual(await instance.start(), true, 'start waits for negotiation');
    instance.stop();
    assert.strictEqual(await instance.start(), true, 'restart after stop');
    instance.stop();
    assert.strictEqual(MockAudioContext.instances.length, 1,
        'media-element audio context is reused across recording sessions');

    const pending = controller(false);
    const cancelled = pending.start();
    pending.stop();
    assert.strictEqual(await cancelled, false, 'stop cancels an in-flight start');
}

(async function () {
    layoutChecks();
    sourceGuardChecks();
    await lifecycleChecks();
    console.log('recording-composite tests passed');
})().catch(error => {
    console.error(error);
    process.exitCode = 1;
});
