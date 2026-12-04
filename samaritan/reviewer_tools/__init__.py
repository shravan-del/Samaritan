"""
Reviewer tooling — NOT part of the original hackathon submission.

Added in December 2026 so the app can be run and reviewed without an AWS
account. Nothing in samaritan/core, samaritan/security, or samaritan/skills
imports from this package; main.py only selects it when SAMARITAN_MOCK_LLM=1.
"""
