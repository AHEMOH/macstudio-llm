// Acoustic echo cancellation for the meeting recorder (calls on loudspeakers): WebRTC's AEC3
// from freedesktop's webrtc-audio-processing, built by ensure_meetings_aec() in setup.sh.
//
//   meetings-aec <echo delay ms>  <stereo.raw  >mono.raw
//
// stdin:  16 kHz s16le, 2 channels — left = microphone, right = call audio (what the speaker played)
// stdout: 16 kHz s16le, 1 channel — the microphone without the call, same number of samples
#include <api/audio/echo_canceller3_config.h>
#include <api/audio/echo_control.h>
#include <modules/audio_processing/aec3/echo_canceller3.h>
#include <modules/audio_processing/include/audio_processing.h>

#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <memory>
#include <optional>

// WebRTC's defaults are made for a listener: while both talk they rather cut the near voice than
// let echo through. Here a speech recogniser reads the result, so the near voice gets more room.
// Measured on real calls (own voice laid over real echo, 263 words): defaults 41 % of the words
// found, these values 54 %, the echo gate 6 %, without any echo 90 % — leaking echo unchanged.
struct Aec3 : webrtc::EchoControlFactory {
    std::unique_ptr<webrtc::EchoControl> Create(int rate, int render, int capture) override {
        webrtc::EchoCanceller3Config c;
        using S = webrtc::EchoCanceller3Config::Suppressor;
        auto &near = c.suppressor.dominant_nearend_detection;   // notice the near voice earlier
        near.enr_threshold = 1.f;
        near.snr_threshold = 10.f;
        near.trigger_threshold = 4;
        near.hold_duration = 80;
        c.suppressor.normal_tuning = S::Tuning(S::MaskingThresholds(.8f, 1.f, .3f),   // suppress later
                                               S::MaskingThresholds(.3f, .5f, .3f), 2.f, .25f);
        return std::make_unique<webrtc::EchoCanceller3>(c, std::nullopt, rate, render, capture);
    }
};

int main(int argc, char **argv) {
    constexpr int kRate = 16000, kFrame = kRate / 100;
    const int delay = argc > 1 ? std::atoi(argv[1]) : 0;

    auto apm = webrtc::AudioProcessingBuilder().SetEchoControlFactory(std::make_unique<Aec3>()).Create();
    if (!apm) return 1;
    webrtc::AudioProcessing::Config cfg;
    cfg.echo_canceller.enabled = true;
    cfg.high_pass_filter.enabled = true;
    apm->ApplyConfig(cfg);   // no noise suppression / gain control: the text needs the plain voice

    const webrtc::StreamConfig sc(kRate, 1);
    int16_t in[2 * kFrame], mic[kFrame], ref[kFrame], out[kFrame];
    for (;;) {
        const size_t n = std::fread(in, 4, kFrame, stdin);
        if (n == 0) break;
        for (size_t i = 0; i < kFrame; i++) {   // a short last frame is padded with silence
            mic[i] = i < n ? in[2 * i] : 0;
            ref[i] = i < n ? in[2 * i + 1] : 0;
        }
        if (apm->ProcessReverseStream(ref, sc, sc, ref) != 0) return 1;
        apm->set_stream_delay_ms(delay);
        if (apm->ProcessStream(mic, sc, sc, out) != 0) return 1;
        if (std::fwrite(out, 2, n, stdout) != n) return 1;
    }
    return std::fflush(stdout) == 0 ? 0 : 1;
}
