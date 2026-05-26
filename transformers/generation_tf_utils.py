import warnings

from .generation import TFGenerationMixin


class TFGenerationMixin(TFGenerationMixin):
    warnings.warn(
        "Importing `TFGenerationMixin` from `src/transformers/generation_tf_utils.py` is deprecated and will "
        "be removed in Transformers v5. Import as `from transformers import TFGenerationMixin` instead.",
        FutureWarning,
    )
