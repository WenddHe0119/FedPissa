from typing import TYPE_CHECKING

from ...utils import _LazyModule


_import_structure = {"processing_wav2vec2_with_lm": ["Wav2Vec2ProcessorWithLM"]}


if TYPE_CHECKING:
    from .processing_wav2vec2_with_lm import Wav2Vec2ProcessorWithLM
else:
    import sys

    sys.modules[__name__] = _LazyModule(__name__, globals()["__file__"], _import_structure, module_spec=__spec__)
