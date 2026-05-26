"""Feature extractor class for DETR."""

import warnings

from ...utils import logging
from .image_processing_detr import DetrImageProcessor


logger = logging.get_logger(__name__)


class DetrFeatureExtractor(DetrImageProcessor):
    def __init__(self, *args, **kwargs) -> None:
        warnings.warn(
            "The class DetrFeatureExtractor is deprecated and will be removed in version 5 of Transformers."
            " Please use DetrImageProcessor instead.",
            FutureWarning,
        )
        super().__init__(*args, **kwargs)
