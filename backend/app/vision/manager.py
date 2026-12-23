"""Vision subsystem manager orchestrating sources, detectors, and events."""

from __future__ import annotations

import asyncio
import time
from typing import Any, Optional

from app.config import settings
from app.cameras.service import camera_service
from app.events.bus import event_bus
from app.identity.service import identity_service
from app.policy.engine import PolicyEngine
from app.policy.permissions import Permission
from .config import VisionSettings
from .frame_sampler import FrameSampler
from .frame_source import FileSource, RTSPSource, TestPatternSource, USBSource, VideoSource
from .registry import DetectorRegistry
from .tracker import SimpleTracker
from .composition import score_camera_quality
from .aggregator import EventAggregator
from .audio import MockAudioProvider
from .recommendation import RecommendationEngine
from .models import CameraQuality, PersonTrack, VisionEventType


LEGACY_CAMERA_IDS = (1, 2, 3, 4)  # cameras with a CAMERA_<n>_RTSP_URL setting


def _audio_payload(observation: Any) -> Optional[dict[str, Any]]:
    if not observation:
        return None
    return {
        "channel": observation.channel,
        "active": observation.active,
        "confidence": observation.confidence,
    }


class VisionManager:
    def __init__(self):
        self.settings = VisionSettings()
        self.sources = self._build_sources()
        self.samplers: list[FrameSampler] = [FrameSampler(source, self.settings.vision_fps) for source in self.sources]
        self.detector_registry = DetectorRegistry(self.settings)
        self.tracker = SimpleTracker(max_age_seconds=self.settings.max_person_track_age_seconds)
        self.aggregator = EventAggregator(debounce_seconds=self.settings.event_debounce_seconds, threshold=self.settings.vision_event_threshold)
        self.audio_provider = MockAudioProvider()
        self.recommendation_engine = RecommendationEngine(
            min_hold_time=self.settings.min_camera_hold_seconds,
            min_score_difference=self.settings.camera_recommendation_minimum_score_difference,
            camera_cooldown=self.settings.camera_switch_cooldown_seconds,
        )
        self.policy_engine = PolicyEngine(
            autonomous_camera_switching=settings.autonomous_camera_switching,
            autonomous_transitions=settings.autonomous_transitions,
            autonomous_stream_start=settings.autonomous_stream_start,
            autonomous_stream_stop=settings.autonomous_stream_stop,
            autonomous_recording=settings.autonomous_recording,
            min_camera_hold_seconds=settings.min_camera_hold_seconds,
            min_ai_action_confidence=settings.min_ai_action_confidence,
            max_consecutive_switches=settings.max_consecutive_switches,
            camera_switch_cooldown_seconds=settings.camera_switch_cooldown_seconds,
        )
        self.running = False
        self._task: asyncio.Task | None = None
        self.camera_quality: dict[int, CameraQuality] = {}
        self.events: list[Any] = []
        self.recommendations: list[dict[str, Any]] = []
        self.policy_decisions: list[dict[str, Any]] = []
        self.current_person_counts: dict[int, int] = {}
        self.current_program = 1
        self.correlation_id = "vision-0"
        # (camera_id, track_id) -> rolling grayscale face crops, for liveness.
        self._face_crop_history: dict[tuple[int, int], list[Any]] = {}
        # Latest per-camera live state, exposed via /api/vision for the
        # frontend to render real overlays/observations instead of demo data.
        self.latest_tracks: dict[int, list[dict[str, Any]]] = {}
        self.latest_identities: dict[int, list[dict[str, Any]]] = {}
        self.latest_frame_size: dict[int, dict[str, int]] = {}

    def _build_sources(self) -> list[VideoSource]:
        sources: list[VideoSource] = []
        for camera_id in LEGACY_CAMERA_IDS:
            url = self._stream_url(camera_id)
            if url:
                sources.append(RTSPSource(camera_id, url, sample_hz=self.settings.vision_fps))

        # Synthetic test patterns only on explicit opt-in (VISION_TEST_PATTERN=true,
        # dev/tests). Without a real camera the manager has nothing to look at
        # and must not publish VISION_RECOMMENDATION / VISION_POLICY_DECISION
        # derived from painted frames.
        if not sources and self.settings.vision_test_pattern:
            for camera_id in range(1, 4):
                sources.append(TestPatternSource(camera_id))

        return sources

    def _stream_url(self, camera_id: int) -> str | None:
        """The URL this manager reads for ``camera_id``, or None.

        The manager runs only for cameras with ``CAMERA_<n>_RTSP_URL``. When
        the rig profile also lists the camera, the rig's URL and stream
        credentials are used, so this manager and the camera's named vision
        input ask the stream registry for the same stream and share one
        capture; a camera whose ``vision_source`` is ``disabled`` is skipped.
        """
        configured = self.settings.rtsp_url(camera_id)
        if not configured:
            return None
        try:
            from app.rig import rig

            camera = rig().camera(camera_id)
        except Exception:  # noqa: BLE001 - an invalid rig.yaml is reported at startup
            return configured
        if camera is None:
            return configured
        if camera.source_mode() == "disabled":
            return None
        return camera.stream_url_with_credentials() or configured

    def has_real_camera_source(self) -> bool:
        """True if any real (RTSP) camera URL is configured, vs. test-pattern only."""
        return any(self.settings.rtsp_url(camera_id) for camera_id in LEGACY_CAMERA_IDS)

    def uses_test_pattern(self) -> bool:
        return any(isinstance(source, TestPatternSource) for source in self.sources)

    def can_start(self) -> bool:
        """A real camera source is the only thing that lets the manager run;
        the explicit VISION_TEST_PATTERN opt-in is the dev-only exception."""
        if self.has_real_camera_source():
            return True
        return bool(self.settings.vision_test_pattern and self.uses_test_pattern())

    async def start(self) -> None:
        # Auto-detect: start once a real camera is configured regardless of
        # vision_enabled; refuse otherwise (never run on synthetic frames).
        if self.running:
            return
        if not self.can_start():
            event_bus.publish(
                {
                    "event": "VISION_NOT_STARTED",
                    "payload": {"reason": "no real camera source configured (CAMERA_<n>_RTSP_URL)"},
                }
            )
            return
        self.running = True
        await self.detector_registry.initialize()
        for source in self.sources:
            await source.connect()
        for sampler in self.samplers:
            await sampler.start()
        self._task = asyncio.create_task(self._run())
        event_bus.publish({"event": "VISION_STARTED", "payload": {"status": "active"}})

    async def stop(self) -> None:
        self.running = False
        if self._task is not None:
            await self._task
        for sampler in self.samplers:
            await sampler.stop()
        for source in self.sources:
            await source.disconnect()
        await self.detector_registry.shutdown()
        event_bus.publish({"event": "VISION_STOPPED", "payload": {"status": "stopped"}})

    async def _run(self) -> None:
        while self.running:
            for sampler in self.samplers:
                frame, metadata = await sampler.get_latest()
                if frame is None or metadata is None:
                    continue
                await self._process_frame(frame, metadata)
            await asyncio.sleep(0.05)

    def _identify_tracks(self, frame: Any, stable_tracks: list, camera_id: int) -> list[dict[str, Any]]:
        """Identity matches for the active tracks of one frame; drops the
        face-crop history of tracks that are no longer active."""
        matches: list[dict[str, Any]] = []
        active_history_keys: set[tuple[int, int]] = set()
        for track in stable_tracks:
            if not track.active:
                continue
            active_history_keys.add((camera_id, track.person_id))
            match = self._identify_track(frame, track, camera_id)
            if match is not None:
                matches.append(match)
        stale_keys = [key for key in self._face_crop_history if key[0] == camera_id and key not in active_history_keys]
        for key in stale_keys:
            del self._face_crop_history[key]
        return matches

    def _identify_track(self, frame: Any, track: Any, camera_id: int) -> Optional[dict[str, Any]]:
        history_key = (camera_id, track.person_id)
        prior_crops = self._face_crop_history.get(history_key, [])
        try:
            match = identity_service.identify_face(
                frame, track.bbox, source=f"camera_{camera_id}", liveness_crop_history=prior_crops
            )
        except Exception:
            match = None
        self._remember_face_crop(frame, track, history_key)
        if match is None:
            return None
        event_bus.publish({
            "event": "IDENTITY_MATCHED",
            "payload": {"camera_id": camera_id, **match},
        })
        self._learn_role_preset(match, camera_id)
        return match

    def _remember_face_crop(self, frame: Any, track: Any, history_key: tuple[int, int]) -> None:
        """Keep the most recent few face crops of a track (used for liveness)."""
        try:
            history = self._face_crop_history.setdefault(history_key, [])
            history.append(identity_service.face_embedder.gray_crop(frame, track.bbox))
            del history[:-5]
        except Exception:  # nosec B110 - a crop that cannot be taken is skipped; the next frame retries
            pass

    def _learn_role_preset(self, match: dict[str, Any], camera_id: int) -> None:
        role = match.get("role")
        current_preset = camera_service.get_current_preset(camera_id)
        if role and current_preset is not None and match.get("live", True):
            try:
                identity_service.record_role_preset_observation(role, camera_id, current_preset)
            except Exception:  # nosec B110 - learning is best-effort; never block the vision loop
                pass

    def _publish_recommendation(self, recommendation: Any) -> None:
        recommendation_payload = {
            "recommended_camera": recommendation.recommended_camera,
            "score": recommendation.score,
            "reason": recommendation.reason,
            "current_program": self.current_program,
        }
        self.recommendations.append(recommendation_payload)
        event_bus.publish({
            "event": "VISION_RECOMMENDATION",
            "payload": recommendation_payload,
        })

        policy_allowed, policy_reason = self.policy_engine.can_action_execute(
            Permission.SWITCH_CAMERA.value,
            actor="ai",
            confidence=recommendation.score,
        )
        policy_decision = {
            **recommendation_payload,
            "policy_allowed": policy_allowed,
            "policy_reason": policy_reason,
            "timestamp": time.time(),
        }
        self.policy_decisions.append(policy_decision)
        event_bus.publish({
            "event": "VISION_POLICY_DECISION",
            "payload": policy_decision,
        })

    async def _process_frame(self, frame: Any, metadata: Any) -> None:
        timestamp = metadata.timestamp
        camera_id = metadata.camera_id
        person_result = await self.detector_registry.process_person(frame, timestamp, camera_id)
        tracks = [
            PersonTrack(
                person_id=0,
                bbox=obj.bbox,
                confidence=obj.confidence,
                first_seen=timestamp,
                last_seen=timestamp,
                velocity=0.0,
                position="center",
                camera_id=camera_id,
            )
            for obj in person_result.objects
        ]

        stable_tracks = self.tracker.update(person_result.objects, timestamp, camera_id)

        identity_matches = self._identify_tracks(frame, stable_tracks, camera_id)

        self.latest_tracks[camera_id] = [
            {
                "person_id": track.person_id,
                "bbox": track.bbox,
                "confidence": track.confidence,
                "position": track.position,
            }
            for track in stable_tracks
            if track.active
        ]
        self.latest_identities[camera_id] = identity_matches
        self.latest_frame_size[camera_id] = {"width": metadata.width, "height": metadata.height}

        quality = score_camera_quality(
            camera_id=camera_id,
            tracks=stable_tracks,
            frame_width=metadata.width,
            frame_height=metadata.height,
            weights={
                "size": self.settings.composition_weight_size,
                "centering": self.settings.composition_weight_centering,
                "headroom": self.settings.composition_weight_headroom,
                "visibility": self.settings.composition_weight_visibility,
            },
        )

        self.camera_quality[camera_id] = quality
        previous_count = self.current_person_counts.get(camera_id, 0)
        current_count = len([track for track in stable_tracks if track.active])
        self.current_person_counts[camera_id] = current_count

        events = []
        events += await self.aggregator.aggregate_person_count(previous_count, current_count, camera_id, self.correlation_id)
        events += await self.aggregator.aggregate_camera_quality(quality, self.correlation_id)

        for event in events:
            event_bus.publish({"event": "VISION_EVENT", "payload": {
                "type": event.event_type,
                "camera_id": event.camera_id,
                "confidence": event.confidence,
                "payload": event.payload,
            }})
            self.events.append(event)

        audio_observation = await self.audio_provider.get_observation()
        quality_scores = {camera_id: metrics.overall_score for camera_id, metrics in self.camera_quality.items()}
        recommendation = self.recommendation_engine.recommend(
            quality_scores=quality_scores,
            current_program=self.current_program,
            reason_hint="Best speaker composition",
        )
        if recommendation.triggered:
            self._publish_recommendation(recommendation)

        event_bus.publish({
            "event": "VISION_OBSERVATION",
            "payload": {
                "camera_id": camera_id,
                "person_count": current_count,
                "quality_score": quality.overall_score,
                "shot": quality.shot,
                "confidence": 1.0,
                "identities": identity_matches,
                "audio": _audio_payload(audio_observation),
            },
        })

    def get_status(self) -> dict[str, Any]:
        return {
            "enabled": self.settings.vision_enabled,
            "active": self.running,
            "real_camera_source": self.has_real_camera_source(),
            "test_pattern": self.uses_test_pattern(),
            "cameras": len(self.sources),
            "vision_fps": self.settings.vision_fps,
            "event_threshold": self.settings.vision_event_threshold,
        }

    def get_camera_quality(self) -> list[dict[str, Any]]:
        return [
            {
                "camera_id": quality.camera_id,
                "overall_score": quality.overall_score,
                "shot": quality.shot,
                "subject_count": quality.subject_count,
            }
            for quality in self.camera_quality.values()
        ]

    def get_camera_tracks(self, camera_id: int) -> dict[str, Any]:
        """Live per-frame detections for `camera_id`: track boxes, any
        identity matches, and the frame size needed to scale bbox pixel
        coordinates into the frontend's overlay (a percentage-based box)."""
        return {
            "tracks": self.latest_tracks.get(camera_id, []),
            "identities": self.latest_identities.get(camera_id, []),
            "frame_size": self.latest_frame_size.get(camera_id),
        }

    def get_events(self) -> list[dict[str, Any]]:
        return [
            {
                "id": event.id,
                "timestamp": event.timestamp,
                "type": event.event_type,
                "camera_id": event.camera_id,
                "confidence": event.confidence,
                "payload": event.payload,
            }
            for event in self.events[-50:]
        ]

    def get_recommendations(self) -> list[dict[str, Any]]:
        return self.recommendations[-50:]

    def get_policy_decisions(self) -> list[dict[str, Any]]:
        return self.policy_decisions[-50:]


vision_manager = VisionManager()
