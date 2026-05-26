import warnings

from .generation import FlaxGenerationMixin


class FlaxGenerationMixin(FlaxGenerationMixin):
    warnings.warn(
        "Importing `FlaxGenerationMixin` from `src/transformers/generation_flax_utils.py` is deprecated and will "
        "be removed in Transformers v5. Import as `from transformers import FlaxGenerationMixin` instead.",
        FutureWarning,
    )
