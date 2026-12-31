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

## Cost policy

- Use free-tier resources with paid overage disabled whenever the service supports it. Pause or reject work at exhaustion; never silently upgrade or switch to paid capacity.
- Material spending decisions and increases require explicit owner approval. Azure budget alerts are not a hard spending cap.
- Sponsored inference and GitHub trials start disabled. Reserve a conservative maximum cost before each metered request, reconcile actual usage, and retain uncertain reservations rather than blindly retrying. Do not enable an allowance until pricing and request limits are approved.
- Publish immutable showroom releases and reuse saved results for public showcase visitors. Private source data is never included in public releases.
