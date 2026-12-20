import { defineRailway, project, service } from "railway/iac";

export const partial = "preflight-app";

export default defineRailway(() => {
  const gateway = service("litellm", {
    build: {
      builder: "DOCKERFILE",
      dockerfilePath: "infrastructure/litellm/Dockerfile",
    },
    healthcheck: "/health/liveliness",
    healthcheckTimeout: 180,
    replicas: 1,
  });

  const api = service("preflight-api", {
    build: { builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    preDeploy: "/app/.venv/bin/alembic -c /app/alembic.ini upgrade head",
    healthcheck: "/healthz",
    healthcheckTimeout: 120,
    replicas: 1,
    tracing: { enabled: false },
  });

  return project("preflight", {
    variables: { managed: false },
    resources: [gateway, api],
  });
});
