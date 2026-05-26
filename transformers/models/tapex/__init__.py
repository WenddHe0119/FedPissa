from typing import TYPE_CHECKING

from ...file_utils import _LazyModule


_import_structure = {"tokenization_tapex": ["TapexTokenizer"]}


if TYPE_CHECKING:
    from .tokenization_tapex import TapexTokenizer


else:
    import sys

    sys.modules[__name__] = _LazyModule(__name__, globals()["__file__"], _import_structure)
