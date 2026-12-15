# SYNCIF Music Studio — Maintainability Study

## Overview

This repository provides a replication package for the
article "Rethinking Software Maintainability in the Era
of AI-Driven Development."

SYNCIF Music Studio is a Python-based music production
and publishing application developed through sustained
human–AI collaboration.

The study examines conventional source-based
maintainability indicators alongside human maintenance
knowledge and readiness in AI-driven software development.

## Source Code Snapshot

- Snapshot date: December 15, 2026
- Programming language: Python
- Python version: 3.11.18
- Analyzed Python files: 91
- Analyzed functions and methods: 612
- Internal static dependency edges: 194
- Radon version: 6.0.1
- Maintainability analyzer version: 9-FL-1

The source files were verified against the original
analysis manifest using SHA-256 hashes.

## Repository Structure

- source/: Analyzed application source code
- assessment/conventional/: Measurement script and results
- assessment/ai-aware/: Questionnaire and assessment results
- documentation/: Development environment information

## Reproducing Conventional Maintainability Results

Install the measurement dependency:

    pip install -r assessment/conventional/requirements.txt

Run the analysis:

    python assessment/conventional/measure_maintainability_fl.py \
        source --out reproduced_results

Compare the reproduced results with the original results:

    diff -u assessment/conventional/results/maintainability_summary.json \
        reproduced_results/maintainability_summary.json

The reproduced summary was verified to be identical
to the original measurement summary in the recorded
development environment.

## Security and Privacy

Google OAuth credentials, API keys, authentication tokens,
private configuration, databases, music files, publication
records, and runtime data are excluded from the intended
public distribution.

The repository is intended for source-code analysis and
research reproducibility, not as a complete operational
distribution of SYNCIF Music Studio.

## Study Scope

This is an exploratory single-case study. The AI-aware
indicators and questionnaire are illustrative instruments,
not a validated general-purpose measurement framework.

The self-assessment results do not establish actual
independent maintenance performance or generalizability.
