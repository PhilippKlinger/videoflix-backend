"""
Serializers for video management and playback tracking.
"""

from django.urls import reverse
from rest_framework import serializers
from video_app.models import Video, VideoProgress, VideoResolution
from .utils import (
    ALLOWED_UPLOAD_EXTENSIONS,
    MAX_UPLOAD_SIZE,
    MAX_VIDEO_DURATION_SECONDS,
    MAX_VIDEO_FPS,
    MAX_VIDEO_LONG_SIDE,
    MAX_VIDEO_SHORT_SIDE,
    parse_frame_rate,
    probe_video,
)


class VideoResolutionSerializer(serializers.ModelSerializer):
    """
    Serializer for VideoResolution model.
    Without file paths: streams are only served through the HLS endpoint (VFX-48).
    """

    class Meta:
        model = VideoResolution
        fields = ["id", "original_video", "resolution"]


class VideoSerializer(serializers.ModelSerializer):
    """
    Serializer for Video model, including resolutions and user progress.
    """

    resolutions = VideoResolutionSerializer(many=True, read_only=True)
    thumbnail_url = serializers.SerializerMethodField()
    user_progress = serializers.SerializerMethodField()
    # Derived from the owner, which the server sets; clients cannot send it.
    visibility = serializers.SerializerMethodField()
    is_own = serializers.SerializerMethodField()

    class Meta:
        model = Video
        # video_file is upload-only: /media/ is not served and the path is internal (VFX-48).
        extra_kwargs = {"video_file": {"write_only": True}}
        # Set by the conversion task only. Status: processing, ready (at least one
        # resolution is playable, others may still convert) or failed.
        read_only_fields = ["status", "conversion_progress", "current_resolution"]
        fields = [
            "id",
            "created_at",
            "title",
            "description",
            "category",
            "video_file",
            "thumbnail_url",
            "conversion_progress",
            "current_resolution",
            "status",
            "resolutions",
            "user_progress",
            "visibility",
            "is_own",
        ]

    def get_visibility(self, obj):
        """
        Return "public" for standard videos and "private" for uploads.
        """
        return "public" if obj.is_standard else "private"

    def get_is_own(self, obj):
        """
        Return True if the current user uploaded the video.
        """
        request = self.context.get("request")
        if not request or not request.user.is_authenticated:
            return False
        return obj.owner_id == request.user.id

    def validate_video_file(self, value):
        """
        Validate type, size and duration of an uploaded video (VFX-27).
        Cheap checks first, ffprobe only for files that pass them.
        """
        if self.instance is not None:
            # A replaced original would never be converted or deleted (VFX-48).
            raise serializers.ValidationError("The video file cannot be replaced.")
        if value is None:
            # An empty form value arrives as None, not as a file.
            raise serializers.ValidationError("This field is required.")
        ext = value.name.split(".")[-1].lower()
        if ext not in ALLOWED_UPLOAD_EXTENSIONS:
            raise serializers.ValidationError("Only MP4 or MOV files are allowed.")
        if value.size > MAX_UPLOAD_SIZE:
            raise serializers.ValidationError("The file must not be larger than 50 MB.")
        self._validate_video_content(value)
        return value

    def _validate_video_content(self, value):
        """
        Check the real container, a video stream, the duration, frame size and frame rate with ffprobe.
        """
        probe = probe_video(value)
        if not probe or not probe.get("streams"):
            raise serializers.ValidationError("The file is not a readable video.")
        video_format = probe.get("format", {})
        format_names = video_format.get("format_name", "").split(",")
        if not set(format_names) & set(ALLOWED_UPLOAD_EXTENSIONS):
            raise serializers.ValidationError("Only MP4 or MOV files are allowed.")
        try:
            duration = float(video_format["duration"])
        except (KeyError, TypeError, ValueError):
            raise serializers.ValidationError("The file is not a readable video.")
        if duration > MAX_VIDEO_DURATION_SECONDS:
            raise serializers.ValidationError("The video must not be longer than 2 minutes.")
        for stream in probe["streams"]:
            self._validate_video_stream(stream)

    def _validate_video_stream(self, stream):
        """
        Reject frames larger than 3840x2160 in either orientation and rates over the fps limit.
        Over -max_pixels ffprobe can exit 0 and report 0x0, so a missing size counts as too large.
        An unknown rate passes: headers can lie anyway, so -fpsmax and the conversion timeout
        limit the worker.
        """
        sides = sorted([stream.get("width", 0), stream.get("height", 0)])
        if not (0 < sides[0] <= MAX_VIDEO_SHORT_SIDE and sides[1] <= MAX_VIDEO_LONG_SIDE):
            raise serializers.ValidationError(
                "The video resolution must not be larger than 3840x2160 (or 2160x3840 in portrait)."
            )
        if parse_frame_rate(stream.get("avg_frame_rate")) > MAX_VIDEO_FPS:
            raise serializers.ValidationError("The video must not have more than 120 frames per second.")

    def validate(self, data):
        """
        Validate required fields for video creation (skip on PATCH).
        """
        if getattr(self, "partial", False):
            return data
        required_fields = ["title", "description", "category", "video_file"]
        errors = {}
        for field in required_fields:
            if field not in data or not data.get(field):
                errors[field] = "This field is required."
        if errors:
            raise serializers.ValidationError(errors)
        return data

    def get_thumbnail_url(self, obj):
        """
        Return absolute URL of the protected thumbnail endpoint (no public /media/).
        """
        request = self.context.get("request")
        if obj.thumbnail_url:
            url = reverse("video-thumbnail", args=[obj.pk])
            if request is not None:
                return request.build_absolute_uri(url)
            else:
                return url
        return None

    def get_user_progress(self, obj):
        """
        Return playback progress in seconds for the current user.
        """
        request = self.context.get("request", None)
        if not request or not request.user.is_authenticated:
            return None
        try:
            progress = VideoProgress.objects.get(user=request.user, video=obj)
            return progress.progress_seconds
        except VideoProgress.DoesNotExist:
            return 0


class SharedVideoSerializer(VideoSerializer):
    """
    Video without per-account progress, for the cache shared by all accounts (VFX-44).
    """

    class Meta(VideoSerializer.Meta):
        fields = [field for field in VideoSerializer.Meta.fields if field != "user_progress"]
