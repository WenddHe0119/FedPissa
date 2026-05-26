"""Feature extractor class for Deformable DETR."""

import warnings

from ...utils import logging
from .image_processing_deformable_detr import DeformableDetrImageProcessor


logger = logging.get_logger(__name__)


class DeformableDetrFeatureExtractor(DeformableDetrImageProcessor):
    def __init__(self, *args, **kwargs) -> None:
        warnings.warn(
            "The class DeformableDetrFeatureExtractor is deprecated and will be removed in version 5 of Transformers."
            " Please use DeformableDetrImageProcessor instead.",
            FutureWarning,
        )
        super().__init__(*args, **kwargs)
