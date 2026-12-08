"""Voice panel DOM acceptance with mocked server, microphone and audio devices."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from playwright.async_api import expect

sys.path.insert(0, str(Path(__file__).resolve().parent))
from browser_lifecycle import BrowserRun, run_browser_main  # noqa: E402

MOCK_DEVICES = r"""
window.originalVoiceAudio = { AudioContext: window.AudioContext, AudioWorkletNode: window.AudioWorkletNode };
const COMPANION_PROVIDERS = [
  {
    id: 'tab',
    source: 'tab',
    preset: null,
    label: 'This Chat',
    protocol: 'anthropic',
    base_host: 'ark.cn-beijing.volces.com',
    default_model: 'ark/seed-evolving',
    suggested_models: [{id: 'ark/seed-evolving', label: 'ark/seed-evolving'}],
  },
  {
    id: 'preset:custom-day1',
    source: 'preset',
    preset: 'custom-day1',
    label: 'day1',
    protocol: 'anthropic',
    base_host: 'relay.example.invalid',
    default_model: 'ark/seed-evolving',
    suggested_models: [
      {id: 'model_api/fast-reasoning', label: 'fast-reasoning (Fast · ~280ms)'},
      {id: 'openai/qwen3.8-27b', label: 'openai/qwen3.8-27b'},
      {id: 'ark/seed-evolving', label: 'ark/seed-evolving'},
    ],
  },
  {
    id: 'preset:custom-dpsk',
    source: 'preset',
    preset: 'custom-dpsk',
    label: 'dpsk',
    protocol: 'openai',
    base_host: 'api.deepseek.com',
    default_model: 'deepseek-chat',
    suggested_models: [
      {id: 'deepseek-flash', label: 'deepseek-flash (Fast)'},
      {id: 'deepseek-chat', label: 'deepseek-chat'},
    ],
  },
];
window.voiceFixture = {
  pcmFrames: 0,
  nextBusy: false,
  sockets: [],
  tracks: [],
  deny: false,
  autoAck: true,
  histories: {},
  companionPrefs: { defaultSelection: null, tabSelections: {} },
  wakePolicy: { enabled: false, wake_words: ['Ted', 'Hey Ted', 'Fairy'], wake_window_seconds: 8, follow_up_window_seconds: 10 },
  applyCompanionUpdate(tab, update) {
    const sel = {
      source: update.source || 'default',
      preset: update.source === 'preset' ? (update.preset || null) : null,
      model: update.model || null,
    };
    if (update.set_default || !tab) {
      this.companionPrefs.defaultSelection = sel.source === 'default' ? null : sel;
    }
    if (tab) {
      if (update.clear_tab_override || sel.source === 'default') {
        delete this.companionPrefs.tabSelections[tab];
      } else {
        this.companionPrefs.tabSelections[tab] = sel;
      }
    }
    return this.buildCompanionStatus(tab);
  },
  buildCompanionStatus(tab) {
    const tabSel = tab ? this.companionPrefs.tabSelections[tab] : null;
    const defSel = this.companionPrefs.defaultSelection;
    const scope = tabSel ? 'tab' : defSel ? 'default' : 'env';
    const selection = tabSel || defSel || {source: 'default', preset: null, model: null};
    let provider = COMPANION_PROVIDERS[0];
    if (selection.source === 'preset') {
      provider = COMPANION_PROVIDERS.find(p => p.preset === selection.preset || p.label === selection.preset) || provider;
    } else if (selection.source === 'tab') {
      provider = COMPANION_PROVIDERS[0];
    }
    const resolved = {
      protocol: provider.protocol,
      model: selection.model || provider.default_model,
      source: selection.source === 'preset' ? provider.id : 'Chat launch env',
    };
    return {
      selection,
      default_selection: defSel,
      scope,
      resolved,
      providers: COMPANION_PROVIDERS,
    };
  },
};
class VoiceSocket {
  static OPEN = 1;
  readyState = 1; bufferedAmount = 0; sent = [];
  constructor(url) {
    this.url = url;
    this.tab = decodeURIComponent(new URL(url).pathname.split('/')[4]);
    this.mode = new URL(url).searchParams.get('ticket').split(':')[1];
    window.voiceFixture.sockets.push(this);
    setTimeout(() => {
      if (window.voiceFixture.nextBusy) {
        window.voiceFixture.nextBusy = false;
        this.emit({type: 'error', fatal: true, message: 'Voice mode is already open for this Chat'});
        this.readyState = 3; this.onclose?.({code: 4009}); return;
      }
      const companion = this.mode === 'companion' ? window.voiceFixture.buildCompanionStatus(this.tab) : null;
      this.emit({
        type: 'ready',
        mode: this.mode,
        audio_available: true,
        ...(companion ? {llm: companion.resolved, companion_llm: companion} : {}),
      });
      if (this.mode === 'companion') this.emit({type: 'history', lines: window.voiceFixture.histories[this.tab] || []});
      this.emit({type: 'state', state: 'listening'});
    }, 20);
  }
  emit(value) { this.onmessage?.({data: JSON.stringify(value)}); }
  send(raw) {
    if (typeof raw !== 'string') { window.voiceFixture.pcmFrames++; return; }
    const value = JSON.parse(raw); this.sent.push(value);
    if (value.type === 'companion_llm') {
      const updated = window.voiceFixture.applyCompanionUpdate(this.tab, value);
      setTimeout(() => this.emit({type: 'companion_llm', llm: updated.resolved, companion_llm: updated}), 5);
      return;
    }
    if (value.type === 'wake_policy') {
      window.voiceFixture.wakePolicy = {
        enabled: Boolean(value.enabled),
        wake_words: Array.isArray(value.wake_words) ? value.wake_words : ['Ted', 'Hey Ted', 'Fairy'],
        wake_window_seconds: value.wake_window_seconds || 8,
        follow_up_window_seconds: value.follow_up_window_seconds || 10,
      };
      setTimeout(() => this.emit({
        type: 'wake_state',
        state: value.enabled ? 'standby' : 'off',
        ...window.voiceFixture.wakePolicy,
      }), 5);
      return;
    }
    if (value.type === 'text' && window.voiceFixture.autoAck) setTimeout(() => {
      const lines = [{role: 'user', text: value.text}, {role: 'assistant', text: 'Remembered: ' + value.text}];
      this.emit({type: 'transcript', role: 'user', text: value.text, call_id: value.call_id});
      this.emit({type: 'delivery', state: 'accepted', call_id: value.call_id});
      this.emit({type: 'reply', text: lines[1].text, turn_id: value.call_id});
      if (this.mode === 'companion') window.voiceFixture.histories[this.tab] = [...(window.voiceFixture.histories[this.tab] || []), ...lines];
    }, 10);
  }
  close() { this.readyState = 3; }
}
window.WebSocket = VoiceSocket;
window.AudioContext = class {
  state = 'running'; sampleRate = 48000; currentTime = 0;
  audioWorklet = {addModule: async () => {}};
  async resume() {} async close() { this.state = 'closed'; }
  createMediaStreamSource() { return {connect() {}}; }
};
window.AudioWorkletNode = class { port = {onmessage: null, close() {}}; connect() {}
    disconnect() {} };
Object.defineProperty(navigator, 'mediaDevices', {value: {getUserMedia: async () => {
  if (window.voiceFixture.deny) throw new DOMException('Permission denied', 'NotAllowedError');
  const track = {stopped: false, stop() { this.stopped = true; }};
  window.voiceFixture.tracks.push(track);
  return {getTracks: () => [track]};
}}});
"""


async def main(browser_run: BrowserRun) -> None:
    base = sys.argv[1]
    output = Path(sys.argv[2])
    parsed = urlparse(base)
    if parsed.hostname not in {"127.0.0.1", "::1"} or parsed.port in {None, 5173, 8173}:
        raise RuntimeError("Use a task-owned loopback Vite server")
    unknown: list[str] = []
    tickets: list[dict] = []
    errors: list[str] = []
    async with browser_run.context(viewport={"width": 1280, "height": 800}) as context:
        await context.add_init_script(MOCK_DEVICES)

        async def route_api(route):
            request = route.request
            url = urlparse(request.url)
            if url.path == "/api/voice/status":
                tab = parse_qs(url.query)["tab_id"][0]
                is_dot = tab == "dot"
                companion_llm = await request.frame.page.evaluate(
                    "(t) => window.voiceFixture.buildCompanionStatus(t)", tab
                )
                await route.fulfill(
                    json={
                        "available": True,
                        "is_dot": is_dot,
                        "modes": ["direct", "companion"],
                        "llm": companion_llm["resolved"],
                        "companion_llm": companion_llm,
                    }
                )
            elif url.path == "/api/voice/companion-llm" and request.method == "PUT":
                body = request.post_data_json
                companion_llm = await request.frame.page.evaluate(
                    "(payload) => window.voiceFixture.applyCompanionUpdate(payload.tab_id, payload)",
                    body,
                )
                await route.fulfill(
                    json={
                        "llm": companion_llm["resolved"],
                        "companion_llm": companion_llm,
                    }
                )
            elif url.path.endswith("/ticket"):
                body = request.post_data_json
                tickets.append(body)
                await route.fulfill(json={"ticket": f"fixture:{body['mode']}"})
            else:
                unknown.append(url.path)
                await route.fulfill(status=500, json={"detail": "Unexpected API"})

        await context.route("**/api/**", route_api)
        page = await context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        await page.goto(base)
        await page.get_by_label("Original Chat message").fill("original draft stays")
        await page.get_by_role("button", name="Open voice mode", exact=True).click()
        await expect(page.get_by_label("Original Chat message")).to_have_count(0)
        await expect(page.get_by_label("Message This Chat", exact=True)).to_be_enabled()
        assert await page.evaluate("voiceFixture.tracks.length") == 0
        assert tickets[-1] == {"mode": "direct"}
        await page.evaluate("voiceFixture.nextBusy = true")
        mode_group = page.get_by_role("group", name="Conversation mode")
        await mode_group.get_by_role("button", name="Companion", exact=True).click()
        await expect(page.get_by_label("Message Companion", exact=True)).to_be_enabled()
        await page.get_by_role("button", name="Voice settings", exact=True).click()
        await expect(page.get_by_label("Companion provider", exact=True)).to_have_value("tab")
        await page.get_by_label("Companion provider", exact=True).select_option(
            "preset:custom-day1"
        )
        await expect(page.get_by_label("Companion model", exact=True)).to_have_value(
            "model_api/fast-reasoning"
        )
        await expect(page.locator(".voice-companion-active")).to_contain_text(
            "Companion · fast-reasoning"
        )
        await page.get_by_label("Companion model", exact=True).select_option("__custom__")
        await page.get_by_label("Custom companion model", exact=True).fill(
            "model_api/custom-fast-v1"
        )
        await page.get_by_role("button", name="Apply", exact=True).click()
        await expect(page.locator(".voice-companion-active")).to_contain_text(
            "Companion · custom-fast-v1"
        )
        await page.get_by_label("Companion model", exact=True).select_option(
            "model_api/fast-reasoning"
        )
        await page.get_by_role("button", name="Set as default companion model", exact=True).click()
        await expect(page.locator(".voice-companion-default-badge").first).to_have_text("Default")
        await page.get_by_label("Wake word mode", exact=True).check()
        await expect(page.get_by_label("Wake state", exact=True)).to_have_text("Standby")
        await expect(page.get_by_label("Wake words", exact=True)).to_have_value(
            "Ted, Hey Ted, Fairy"
        )
        await page.get_by_label("Wake word mode", exact=True).uncheck()
        await expect(page.get_by_label("Wake state", exact=True)).to_have_count(0)
        await page.keyboard.press("Escape")
        await expect(page.get_by_role("dialog", name="Voice settings")).to_have_count(0)

        # Verify Companion defaults to showing only the latest Q&A round and expands on click.
        await page.get_by_label("Message Companion", exact=True).fill("Earlier scoping question")
        await page.get_by_role("button", name="Send", exact=True).click()
        await expect(
            page.get_by_label("Conversation").get_by_text(
                "Remembered: Earlier scoping question", exact=False
            )
        ).to_be_visible()

        await page.get_by_label("Message Companion", exact=True).fill("Use the saved plan")
        await page.get_by_role("button", name="Send", exact=True).click()
        await expect(page.get_by_label("Message Companion", exact=True)).to_have_value("")
        await page.evaluate("""
            const socket = voiceFixture.sockets.findLast(s => s.readyState === 1);
            socket.emit({type: 'relay', ok: true, state: 'accepted', text: 'Apply the saved plan'});
        """)
        await expect(
            page.get_by_label("Conversation").get_by_text(
                "Remembered: Use the saved plan", exact=False
            )
        ).to_be_visible()
        await expect(
            page.get_by_label("Conversation").get_by_text("Sent to this Chat:", exact=False)
        ).to_be_visible()
        await expect(
            page.get_by_label("Conversation").get_by_text("Earlier scoping question", exact=False)
        ).to_have_count(0)
        await page.get_by_role("button", name="Toggle transcript", exact=True).click()
        await expect(
            page.get_by_label("Conversation").get_by_text(
                "Remembered: Earlier scoping question", exact=True
            )
        ).to_be_visible()
        await page.get_by_role("button", name="Toggle transcript", exact=True).click()
        await expect(
            page.get_by_label("Conversation").get_by_text("Earlier scoping question", exact=False)
        ).to_have_count(0)

        await page.get_by_role("button", name="Close voice mode", exact=True).first.click()
        assert await page.evaluate("voiceFixture.sockets.every(s => s.readyState === 3)")
        await expect(page.get_by_label("Original Chat message")).to_have_value(
            "original draft stays"
        )
        await page.get_by_role("button", name="Open voice mode", exact=True).click()
        await expect(
            mode_group.get_by_role("button", name="Companion", exact=True)
        ).to_have_attribute("aria-pressed", "true")
        await expect(
            page.get_by_label("Conversation").get_by_text(
                "Remembered: Use the saved plan", exact=False
            )
        ).to_be_visible()

        await page.evaluate("voiceFixture.deny = true")
        await page.get_by_role("button", name="Start microphone", exact=True).click()
        await expect(page.get_by_role("alert")).to_contain_text("permission was denied")
        await expect(page.get_by_label("Message Companion", exact=True)).to_be_enabled()
        await page.evaluate("voiceFixture.deny = false")
        await page.get_by_role("button", name="Start microphone", exact=True).click()
        await expect(page.get_by_role("button", name="Stop microphone", exact=True)).to_be_visible()
        await page.get_by_role("button", name="chat-b", exact=True).click()
        assert await page.evaluate("voiceFixture.tracks.every(t => t.stopped)")
        assert await page.evaluate("voiceFixture.sockets.every(s => s.readyState === 3)")
        await page.get_by_role("button", name="Open voice mode", exact=True).click()
        await expect(page.get_by_label("Message This Chat", exact=True)).to_be_enabled()
        # Verify global default companion provider/model applies to new Chats and supports per-Chat override + reset.
        await mode_group.get_by_role("button", name="Companion", exact=True).click()
        await page.get_by_role("button", name="Voice settings", exact=True).click()
        await expect(page.get_by_label("Companion provider", exact=True)).to_have_value(
            "preset:custom-day1"
        )
        await expect(page.get_by_label("Companion model", exact=True)).to_have_value(
            "model_api/fast-reasoning"
        )
        await expect(page.locator(".voice-companion-default-badge").first).to_have_text("Default")
        await page.get_by_label("Companion provider", exact=True).select_option(
            "preset:custom-dpsk"
        )
        await expect(page.get_by_label("Companion model", exact=True)).to_have_value(
            "deepseek-flash"
        )
        await expect(
            page.get_by_role("button", name="Set as default companion model", exact=True)
        ).to_be_visible()
        await page.get_by_label("Companion provider", exact=True).select_option("__default__")
        await expect(page.get_by_label("Companion provider", exact=True)).to_have_value(
            "preset:custom-day1"
        )
        await page.keyboard.press("Escape")
        for width in (390, 320):
            await page.set_viewport_size({"width": width, "height": 800})
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        await page.set_viewport_size({"width": 1280, "height": 800})
        await mode_group.get_by_role("button", name="This Chat", exact=True).click()
        await expect(page.get_by_label("Message This Chat", exact=True)).to_be_enabled()
        await page.get_by_role("button", name="Start microphone", exact=True).click()
        assert await page.evaluate("voiceFixture.tracks.filter(t => !t.stopped).length") == 1
        await page.get_by_role("button", name="Stop microphone", exact=True).click()
        assert await page.evaluate("voiceFixture.tracks.every(t => t.stopped)")

        await page.evaluate("voiceFixture.autoAck = false")
        await page.get_by_label("Message This Chat", exact=True).fill("Do not lose this message")
        await page.get_by_role("button", name="Send", exact=True).click()
        await page.evaluate("voiceFixture.sockets.at(-1).onclose()")
        await expect(page.get_by_role("alert").first).to_contain_text("Delivery unconfirmed")
        await page.get_by_role("button", name="Retry", exact=True).click()
        await expect(page.get_by_label("Message This Chat", exact=True)).to_be_enabled()
        await expect(page.get_by_label("Message This Chat", exact=True)).to_have_value(
            "Do not lose this message"
        )
        assert (
            await page.evaluate(
                "voiceFixture.sockets.at(-1).sent.filter(m => m.type === 'text').length"
            )
            == 0
        )
        await page.get_by_role(
            "button", name="Keep draft and clear receipt warning", exact=True
        ).click()
        await expect(page.get_by_label("Message This Chat", exact=True)).to_have_value(
            "Do not lose this message"
        )

        await page.get_by_role("button", name="dot", exact=True).click()
        await page.get_by_role("button", name="Open voice mode", exact=True).click()
        await expect(page.get_by_label("Message Dot", exact=True)).to_be_enabled()
        await expect(mode_group.get_by_role("button", name="Dot", exact=True)).to_be_enabled()
        await expect(mode_group.get_by_role("button", name="Dot", exact=True)).to_have_attribute(
            "aria-pressed", "true"
        )
        await expect(mode_group.get_by_role("button", name="Companion", exact=True)).to_be_enabled()
        await expect(mode_group.locator("button")).to_have_count(2)
        assert tickets[-1] == {"mode": "direct"}
        await mode_group.get_by_role("button", name="Companion", exact=True).click()
        await expect(page.get_by_label("Message Companion", exact=True)).to_be_enabled()
        assert tickets[-1] == {"mode": "companion"}
        await page.get_by_role("button", name="Voice settings", exact=True).click()
        await expect(page.get_by_label("Companion provider", exact=True)).to_be_visible()
        await expect(page.get_by_label("Companion model", exact=True)).to_be_visible()
        await page.keyboard.press("Escape")
        await mode_group.get_by_role("button", name="Dot", exact=True).click()
        await expect(page.get_by_label("Message Dot", exact=True)).to_be_enabled()
        assert tickets[-1] == {"mode": "direct"}
        await page.get_by_role("button", name="Show second pane", exact=True).click()
        main_pane = page.locator("section.pane").first
        side_pane = page.locator("section.pane").last
        await side_pane.get_by_role("button", name="Open voice mode", exact=True).click()
        await expect(side_pane.get_by_label("Message This Chat", exact=True)).to_be_enabled()
        await main_pane.get_by_role("button", name="Start microphone", exact=True).click()
        await side_pane.get_by_role("button", name="Start microphone", exact=True).click()
        await expect(
            main_pane.get_by_role("button", name="Start microphone", exact=True)
        ).to_be_visible()
        await expect(
            side_pane.get_by_role("button", name="Stop microphone", exact=True)
        ).to_be_visible()
        assert await page.evaluate("voiceFixture.tracks.filter(t => !t.stopped).length") == 1
        await page.get_by_role("button", name="Hide second pane", exact=True).click()
        assert await page.evaluate("voiceFixture.tracks.every(t => t.stopped)")
        # Exercise the real browser capture worklet and playback with synthetic audio.
        # This verifies PCM transport without requesting a physical microphone.
        await page.evaluate(r"""
            window.AudioContext = originalVoiceAudio.AudioContext;
            window.AudioWorkletNode = originalVoiceAudio.AudioWorkletNode;
            navigator.mediaDevices.getUserMedia = async () => {
              const context = new AudioContext();
              await context.resume();
              const oscillator = context.createOscillator();
              const destination = context.createMediaStreamDestination();
              oscillator.connect(destination);
              oscillator.start();
              for (const track of destination.stream.getTracks()) {
                const stop = track.stop.bind(track);
                track.stop = () => { stop(); oscillator.stop(); context.close(); };
              }
              return destination.stream;
            };
        """)
        await page.get_by_role("button", name="Start microphone", exact=True).click()
        await page.wait_for_function("voiceFixture.pcmFrames > 0")
        # Only natural AudioBufferSource completion acknowledges a segment.
        await page.evaluate("""
            voiceFixture.autoAck = true;
            const socket = voiceFixture.sockets.findLast(s => s.readyState === 1);
            socket.emit({type: 'audio', sample_rate: 16000, id: 501});
            socket.onmessage({data: new Int16Array(16000).buffer});
        """)
        assert await page.evaluate("""!voiceFixture.sockets.findLast(s => s.readyState === 1)
            .sent.some(m => m.type === 'audio_played' && m.id === 501)""")
        await page.wait_for_function("""voiceFixture.sockets.findLast(s => s.readyState === 1)
            .sent.some(m => m.type === 'audio_played' && m.id === 501)""")
        assert await page.evaluate("""voiceFixture.sockets.findLast(s => s.readyState === 1)
            .sent.filter(m => m.type === 'audio_played' && m.id === 501).length""") == 1

        # Raw voice activity and unconfirmed background speech must not stop audio.
        await page.evaluate("""
            const socket = voiceFixture.sockets.findLast(s => s.readyState === 1);
            socket.emit({type: 'audio', sample_rate: 16000, id: 502});
            socket.onmessage({data: new Int16Array(96000).buffer});
            socket.emit({type: 'vad', speaking: true});
            socket.emit({type: 'input_candidate', text: 'Background speech to discard'});
        """)
        await expect(page.get_by_role("button", name="Stop speaking", exact=True)).to_be_visible()
        await expect(
            page.get_by_text("Heard during playback · Not sent:", exact=False)
        ).to_contain_text("Background speech to discard")
        assert await page.evaluate("""voiceFixture.sockets.findLast(s => s.readyState === 1)
            .sent.filter(m => m.type === 'text').length""") == 0
        await page.get_by_role("button", name="Dismiss", exact=True).click()
        await expect(page.get_by_role("button", name="Send this", exact=True)).to_have_count(0)
        assert await page.evaluate("""voiceFixture.sockets.findLast(s => s.readyState === 1)
            .sent.filter(m => m.type === 'text').length""") == 0
        await page.evaluate("""
            const socket = voiceFixture.sockets.findLast(s => s.readyState === 1);
            socket.emit({type: 'input_candidate', text: 'Candidate to edit first'});
        """)
        await page.get_by_role("button", name="Edit candidate", exact=True).click()
        await expect(page.get_by_role("button", name="Edit candidate", exact=True)).to_have_count(0)
        await expect(page.get_by_label("Message Dot", exact=True)).to_have_value(
            "Candidate to edit first"
        )
        assert await page.evaluate("""voiceFixture.sockets.findLast(s => s.readyState === 1)
            .sent.filter(m => m.type === 'text').length""") == 0
        await page.get_by_label("Message Dot", exact=True).fill("")
        await page.get_by_role("button", name="Voice settings", exact=True).click()
        await page.get_by_label("Speech engine").select_option("cpu")
        await expect(page.get_by_label("Speaking voice")).to_be_disabled()
        await expect(page.locator(".voice-pop-hint")).to_contain_text(
            "CPU runs built-in SenseVoice + Kokoro locally"
        )
        await page.keyboard.press("Escape")
        await expect(page.locator(".voice-picker-trigger").first).to_contain_text("Kokoro (CPU)")
        assert await page.evaluate("""voiceFixture.sockets.findLast(s => s.readyState === 1)
            .sent.some(m => m.type === 'backend' && m.mode === 'cpu')""")
        # When distilled Fairy · Lite CPU model is installed, CPU mode defaults to Fairy and allows CPU voice switching.
        await page.evaluate("""
            const socket = voiceFixture.sockets.findLast(s => s.readyState === 1);
            socket.emit({
                type: 'ready',
                sample_rate: 16000,
                mode: 'direct',
                audio_available: true,
                voices: [{id: 'default', label: 'Serena'}, {id: 'zzz_fairy', label: 'Fairy · S1-Ultra'}],
                cpu_voices: [
                    {id: 'fairy_cpu', label: 'Fairy · Lite (CPU)'},
                    {id: 'kokoro_zh', label: 'Kokoro · Xiaoxiao (CPU)'},
                ],
                backends: {asr: 'cpu', tts: 'cpu'},
            });
        """)
        await expect(page.locator(".voice-picker-trigger").first).to_contain_text("Fairy (CPU)")
        await page.get_by_role("button", name="Voice settings", exact=True).click()
        await expect(page.get_by_label("Speaking voice")).to_be_enabled()
        await expect(page.get_by_label("Speaking voice")).to_have_value("fairy_cpu")
        await expect(page.locator(".voice-pop-hint")).to_contain_text(
            "CPU runs SenseVoice + distilled Fairy · Lite locally"
        )
        await page.get_by_label("Speaking voice").select_option("kokoro_zh")
        await page.keyboard.press("Escape")
        await expect(page.locator(".voice-picker-trigger").first).to_contain_text("Kokoro (CPU)")
        assert await page.evaluate("""voiceFixture.sockets.findLast(s => s.readyState === 1)
            .sent.some(m => m.type === 'voice' && m.id === 'kokoro_zh')""")
        await page.evaluate("""
            const socket = voiceFixture.sockets.findLast(s => s.readyState === 1);
            socket.emit({type: 'vad', speaking: false});
            socket.emit({type: 'input_candidate', text: 'Confirmed decision from speech'});
        """)
        await expect(page.get_by_role("button", name="Stop speaking", exact=True)).to_be_visible()
        assert await page.evaluate("""!voiceFixture.sockets.findLast(s => s.readyState === 1)
            .sent.some(m => m.type === 'audio_played' && m.id === 502)""")
        await page.get_by_role("button", name="Send this", exact=True).click()
        await expect(page.get_by_role("button", name="Send this", exact=True)).to_have_count(0)
        assert (
            await page.evaluate("""voiceFixture.sockets.findLast(s => s.readyState === 1)
            .sent.filter(m => m.type === 'text').map(m => m.text)""")
            == ["Confirmed decision from speech"]
        )
        await page.get_by_role("button", name="Stop speaking", exact=True).click()
        await expect(page.get_by_role("button", name="Stop speaking", exact=True)).to_have_count(0)
        assert await page.evaluate("""!voiceFixture.sockets.findLast(s => s.readyState === 1)
            .sent.some(m => m.type === 'audio_played' && m.id === 502)""")
        assert await page.evaluate(
            "voiceFixture.sockets.findLast(s => s.readyState === 1).sent.some(m => m.type === 'playback' && m.playing)"
        )
        assert await page.evaluate(
            "voiceFixture.sockets.findLast(s => s.readyState === 1).sent.at(-1).type === 'interrupt'"
        )
        # The server's ordered stop ACK permits later standalone delivery speech.
        await page.evaluate("""
            const socket = voiceFixture.sockets.findLast(s => s.readyState === 1);
            socket.emit({type: 'stop_audio'});
            socket.emit({type: 'audio', sample_rate: 16000, id: 503});
            socket.onmessage({data: new Int16Array(16000).buffer});
        """)
        await page.wait_for_function("""voiceFixture.sockets.findLast(s => s.readyState === 1)
            .sent.some(m => m.type === 'audio_played' && m.id === 503)""")
        assert await page.evaluate("""!voiceFixture.sockets.findLast(s => s.readyState === 1)
            .sent.some(m => m.type === 'audio_played' && m.id === 502)""")
        await page.get_by_role("button", name="Stop microphone", exact=True).click()
        hold_btn = page.get_by_role("button", name="Hold to talk", exact=True)
        await hold_btn.dispatch_event("pointerdown")
        await expect(page.get_by_role("button", name="Stop microphone", exact=True)).to_be_visible()
        # Releasing outside the button must still end push-to-talk and preserve the flushed utterance.
        await page.evaluate("window.dispatchEvent(new PointerEvent('pointerup'))")
        await expect(
            page.get_by_role("button", name="Start microphone", exact=True)
        ).to_be_visible()
        assert await page.evaluate("""voiceFixture.sockets.findLast(s => s.readyState === 1)
            .sent.some(m => m.type === 'flush')""")
        assert await page.evaluate("""voiceFixture.sockets.findLast(s => s.readyState === 1)
            .sent.some(m => m.type === 'mute' && m.muted === true && m.cancel === false)""")
        await page.get_by_role("button", name="Voice settings", exact=True).click()
        await page.get_by_label("Speech engine").select_option("auto")
        await page.keyboard.press("Escape")
        await page.evaluate("""
            const socket = voiceFixture.sockets.findLast(s => s.readyState === 1);
            socket.emit({type: 'backends', backends: {asr: 'service-cpu:sensevoice', tts: 'service-cpu:kokoro'}});
        """)
        await expect(page.locator(".voice-badge")).to_have_text("CPU")
        await page.evaluate("""
            const socket = voiceFixture.sockets.findLast(s => s.readyState === 1);
            socket.emit({type: 'backends', backends: {asr: 'service:qwen3-asr', tts: 'service:qwen3-tts'}});
        """)
        await expect(page.locator(".voice-badge")).to_have_text("GPU")
        for width in (1280, 720, 390, 320):
            await page.set_viewport_size({"width": width, "height": 800})
            await expect(
                page.get_by_role("button", name="Start microphone", exact=True)
            ).to_be_in_viewport()
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            await page.screenshot(path=str(output / f"voice-{width}.png"))
        assert not errors, errors
        assert not unknown, unknown
        (output / "report.json").write_text(
            json.dumps(
                {
                    "result": "PASS",
                    "checks": [
                        "direct default",
                        "companion history",
                        "companion provider/model live switching, custom model and global default inheritance",
                        "no implicit microphone",
                        "permission denial",
                        "KeepAlive Chat switching releases resources",
                        "split panes transfer exclusive audio ownership",
                        "uncertain send preserves draft",
                        "Dot direct",
                        "real AudioWorklet PCM capture and playback interruption",
                        "only natural playback completion acknowledges audio",
                        "raw voice activity preserves playback",
                        "speech candidates require confirmation; dismiss never sends; edit moves to draft",
                        "CPU speech engine selection and push-to-talk flush",
                        "desktop/mobile/narrow layouts",
                    ],
                    "mocked": [
                        "Hub API",
                        "WebSocket",
                        "microphone",
                        "physical microphone (synthetic WebAudio capture and playback verified)",
                    ],
                },
                indent=2,
            )
        )


if __name__ == "__main__":
    run_browser_main(main)
