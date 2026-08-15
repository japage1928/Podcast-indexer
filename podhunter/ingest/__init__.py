"""Ingestion: discovery, fetch, validate, score, dedupe, ingest, index.

Intentionally free of re-exports. `repo.podcasts` imports `ingest.platforms`,
so an eager `from .pipeline import Crawler` here would make importing any repo
module drag in the pipeline, which imports the repos back -- a circular import
that only stays quiet while the import order happens to be favourable. Import
the concrete module instead: `from podhunter.ingest.pipeline import Crawler`.
"""
