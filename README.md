# model-router-cloud-only

Cloud-only GitHub Actions harness for TASK-000004. It runs on GitHub-hosted runners, persists a cache, exercises FFmpeg, and uploads a result artifact. No workstation credentials or local CLI fallback are used.

Cloud L1-L3 inference is intentionally gated: the workflow reports a clear blocked status until an approved cloud executor is configured. No paid API is assumed.
