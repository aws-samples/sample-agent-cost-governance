"""The agent fleet that runs on Amazon Bedrock AgentCore Runtime.

This package is the only tree copied into the container image, so it imports neither
``e2e``. The shared vocabulary it owns lives in
``agents.common.contract``.
"""
