"""The recommended embedding and reranker model ids, declared once.

Spec docker-deploy-hardening, Requirement 19. A config.yaml must name its
models: a missing ``embedding.model`` (or ``reranker.model`` with the reranker
enabled) is an error, and these values are never filled in. They are what the
config templates, the seed stub of ``paths.py`` and the Dockerfile name, and
the example in the error message. ``scripts/check_model_defaults.py`` reports
any of those locations that names another id.
"""

RECOMMENDED_EMBEDDING_MODEL = "BAAI/bge-m3"
RECOMMENDED_RERANKER_MODEL = "BAAI/bge-reranker-v2-m3"
