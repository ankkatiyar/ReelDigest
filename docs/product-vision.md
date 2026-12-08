# ReelDigest product vision

Last updated: 2026-12-08.

## Purpose

ReelDigest turns saved online content into a self-organising, searchable and
connected personal knowledge library. It currently accepts Instagram, YouTube
and Facebook links through Telegram, extracts available speech and on-screen
text, generates a summary and preserves the result in a local archive.

The library—not the individual video summary—is the long-term product.

The guiding principle is **automatic by default, editable by the user**.

## Intended user value

A user should be able to save useful content without manually maintaining
folders or metadata. ReelDigest should progressively:

1. Extract and preserve useful source evidence.
2. Summarise and classify the content.
3. Identify topics, key points, claims, recommendations and named entities.
4. Organise items into useful collections.
5. Make everything searchable.
6. Connect related saved material.
7. Support evidence-grounded questions, comparisons and synthesis.
8. Help turn accumulated knowledge into notes, guides and research outputs.

Advanced capabilities are delivered only after the underlying data and
retrieval quality justify them.

## Product principles

- **Preserve evidence.** Keep original URLs, transcript/OCR text and timestamps
  where available. Summaries and generated answers must remain traceable.
- **Claims are not verified facts.** A source's claim remains labelled as such.
- **Automatic does not mean irreversible.** Automated values and user overrides
  are separate; re-enrichment must not erase corrections.
- **Failure isolation.** Enrichment or indexing failure must not invalidate a
  successful download, transcription, OCR result or original summary.
- **Proportionate technology.** Reuse the existing single-process, SQLite,
  local-model architecture until measurements justify more infrastructure.
- **Ownership is mandatory.** Every new record and retrieval path is scoped to
  its owner; unknown identities fail closed.
- **Useful output over AI volume.** Bounded metadata and relevant results are
  preferable to excessive tags, categories or verbose generated text.

## Current release direction

The immediate goal is a useful self-organising library for the single owner:

- timestamped evidence for new items;
- bounded automatic enrichment;
- searchable enriched metadata;
- secure, mobile-friendly web browsing;
- editable categories/topics and custom collections;
- deterministic smart collections and explainable related-content suggestions.

The existing Telegram workflow remains supported throughout.

## Deferred capabilities

These are directional, not commitments for the current release:

- contradiction and knowledge-gap detection;
- topic evolution and recurring-theme analysis;
- library-wide Q&A and synthesis;
- study guides, flashcards and research briefs;
- proactive alerts and personalised digests;
- additional content sources and direct uploads;
- general multi-user accounts, hosted processing and subscriptions.

## Success criteria

The product is improving when users can find, understand, connect and reuse
saved information with less manual effort. Measure processing reliability,
classification quality, evidence correctness, retrieval relevance, processing
latency and the frequency of user corrections—not the number of AI features.
