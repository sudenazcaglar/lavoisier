# Lavoisier

Multimodal AI-powered digital showroom platform built on Microsoft Azure.

## Development

Python 3.12. From the repository root:

```bash
python -m pip install -r backend/requirements-dev.txt
python -m unittest discover -s tests -v
python -m uvicorn backend.app.main:app --reload
```

The initial backend exposes `GET /health`. Product features will be developed in stages.

## Configuration and secrets

- Local: copy `.env.example` to `.env` only when configuration is needed. Never commit actual secrets.
- Azure runtime: use managed identities for Azure resources and Key Vault references for unavoidable secrets. Set `LAVOISIER_ENVIRONMENT=production` explicitly when deploying; production must not use a local `.env` file.
- GitHub deployment: use short-lived Azure authentication through OIDC instead of a long-lived Azure client secret. GitHub Actions checks do not require production credentials.
- Generate a random session signing key for each deployment. The sample configuration contains no credentials. Do not send keys in chat or store them in source control.

Azure foundation and Foundry templates support manual plan/apply deployment. The backend model client uses Azure CLI authentication locally and the assigned managed identity in production. Inference is not exposed through a public route; access and usage controls must be implemented before enabling it. Public sponsored AI trials will launch disabled and will be enabled only by the owner.
