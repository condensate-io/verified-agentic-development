"""Small deterministic language modules for inclusive integer range validation."""

from __future__ import annotations

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

RANGES = {
    "python": "def in_range(value: int) -> bool:\n    return {lo} <= value <= {hi}\n",
    "typescript": "export function inRange(value: number): boolean {{\n  return Number.isInteger(value) && value >= {lo} && value <= {hi};\n}}\n",
    "javascript": "export function inRange(value) {{\n  return Number.isInteger(value) && value >= {lo} && value <= {hi};\n}}\n",
    "go": "package validation\n\nfunc InRange(value int) bool {{\n\treturn value >= {lo} && value <= {hi}\n}}\n",
    "rust": "pub const fn in_range(value: i32) -> bool {{\n    value >= {lo} && value <= {hi}\n}}\n",
    "php": "<?php\nfunction inRange(int $value): bool {{\n    return $value >= {lo} && $value <= {hi};\n}}\n",
    "sql": "SELECT :value BETWEEN {lo} AND {hi} AS in_range;\n",
}


class RangeRule(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    minimum: int = Field(ge=-2147483648)
    maximum: int = Field(le=2147483647)

    @model_validator(mode="after")
    def ordered(self):
        if self.minimum > self.maximum:
            raise ValueError("inverted bounds")
        return self

    def render(self, language: str) -> str:
        if language not in RANGES:
            raise ValueError("range capability gap")
        return RANGES[language].format(lo=self.minimum, hi=self.maximum)


class Container(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    image: str = Field(pattern=r"^[a-z0-9][a-z0-9./_-]*:[a-zA-Z0-9_.-]+$")
    port: int = Field(ge=1, le=65535)
    health_path: str = Field(pattern=r"^/[a-zA-Z0-9/_-]*$")

    def render(self, platform: str) -> str:
        if platform == "compose":
            service = {
                "image": self.image,
                "ports": [f"127.0.0.1:{self.port}:{self.port}"],
                "healthcheck": {
                    "test": [
                        "CMD",
                        "wget",
                        "-q",
                        "--spider",
                        f"http://localhost:{self.port}{self.health_path}",
                    ]
                },
            }
            return yaml.safe_dump({"services": {"app": service}}, sort_keys=False)
        if platform == "kubernetes":
            container = {
                "name": "app",
                "image": self.image,
                "readinessProbe": {
                    "httpGet": {"port": self.port, "path": self.health_path}
                },
            }
            return yaml.safe_dump(
                {
                    "apiVersion": "v1",
                    "kind": "Pod",
                    "metadata": {"name": "app"},
                    "spec": {"containers": [container]},
                },
                sort_keys=False,
            )
        raise ValueError("container template needs compose or kubernetes")

    def deployment(self, platform: str, provider: str, name: str) -> str:
        """Generate an offline service proposal for the selected target."""
        import json
        import re

        if not re.fullmatch(r"[a-z][a-z0-9-]{0,60}[a-z0-9]", name):
            raise ValueError("invalid deployment name")
        base = {"name": name, "image": self.image}
        http = {"path": self.health_path, "port": self.port}
        if platform == "kubernetes" and provider in {"private", "self-hosted"}:
            pod = yaml.safe_load(self.render("kubernetes"))
            pod["metadata"]["name"] = name
            pod["spec"]["containers"][0]["name"] = name
            return yaml.safe_dump(pod, sort_keys=False)
        if platform != "managed":
            raise ValueError("incompatible managed deployment platform")
        if provider == "aws":
            task = {
                **base,
                "essential": True,
                "portMappings": [{"containerPort": self.port}],
                "healthCheck": {
                    "command": [
                        "CMD",
                        "wget",
                        "-q",
                        "--spider",
                        f"http://localhost:{self.port}{self.health_path}",
                    ]
                },
            }
            return json.dumps(
                {
                    "family": name,
                    "networkMode": "awsvpc",
                    "requiresCompatibilities": ["FARGATE"],
                    "cpu": "256",
                    "memory": "512",
                    "containerDefinitions": [task],
                },
                indent=2,
            )
        if provider == "gcp":
            service = {
                **base,
                "ports": [{"containerPort": self.port}],
                "startupProbe": {"httpGet": http},
            }
            return yaml.safe_dump(
                {
                    "apiVersion": "serving.knative.dev/v1",
                    "kind": "Service",
                    "metadata": {"name": name},
                    "spec": {"template": {"spec": {"containers": [service]}}},
                },
                sort_keys=False,
            )
        if provider == "azure":
            app = {**base, "probes": [{"type": "Readiness", "httpGet": http}]}
            return yaml.safe_dump(
                {
                    "name": name,
                    "properties": {
                        "configuration": {
                            "ingress": {"external": False, "targetPort": self.port}
                        },
                        "template": {"containers": [app]},
                    },
                },
                sort_keys=False,
            )
        raise ValueError("provider capability gap")
