// ATEM state structure

#pragma once

#include <vector>
#include <string>
#include <ctime>

struct AtemInputState {
    int id;
    std::string name;
    std::string short_name;
    std::string type;
    bool connected;
    bool program_tally;
    bool preview_tally;
};

// One RTMP status transition reported by the SDK (NotifyStatus callback).
struct AtemStreamStatusEvent {
    time_t timestamp;
    std::string state;  // idle | connecting | streaming | stopping | unknown
    std::string error;  // none | invalid_state | unknown
};

// Read-only RTMP streaming telemetry (IBMDSwitcherStreamRTMP). Units follow
// the ATEM SDK manual: cache_used is 0.0-1.0, encoding_bitrate is bits per
// second, duration_frames is the streaming duration in frames as last
// received after RequestDuration(). The stream key is never exposed; only
// whether one is configured.
struct AtemStreamDiagnostics {
    bool supported = false;          // switcher exposes IBMDSwitcherStreamRTMP
    bool sdk_connected = false;
    bool is_streaming = false;       // IsStreaming()
    std::string state = "unknown";   // GetStatus() state
    std::string error = "unknown";   // GetStatus() error
    double cache_used = 0.0;
    unsigned int encoding_bitrate = 0;
    unsigned long long duration_frames = 0;
    std::string timecode;            // HH:MM:SS:FF, empty if unavailable
    std::string service_name;
    std::string url_host;            // host part of the RTMP URL only
    bool key_configured = false;
    unsigned int video_bitrate_low = 0;
    unsigned int video_bitrate_high = 0;
    bool can_stream_rtmps = false;
    time_t last_status_change = 0;   // wall clock of the last NotifyStatus
    time_t timestamp = 0;            // when this snapshot was taken
    std::vector<AtemStreamStatusEvent> recent_events;  // oldest first
};

struct AtemState {
    bool connected;
    int program_input;
    int preview_input;
    bool streaming;
    bool recording;
    bool transition_in_progress;
    std::vector<AtemInputState> inputs;
    time_t timestamp;
    // Wall-clock time of the last SDK callback that changed cached state
    // (0 until the first change). Lets the backend detect a stale bridge.
    time_t last_change;
};
