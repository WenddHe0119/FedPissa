import warnings

from .generation import GenerationMixin


class GenerationMixin(GenerationMixin):
    warnings.warn(
        "Importing `GenerationMixin` from `src/transformers/generation_utils.py` is deprecated and will "
        "be removed in Transformers v5. Import as `from transformers import GenerationMixin` instead.",
        FutureWarning,
    )
