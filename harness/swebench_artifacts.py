"""Small, testable boundaries between agent inputs, traces, and grading."""


def agent_input(row: dict) -> dict:
    return {key: row[key] for key in ('instance_id', 'repo', 'base_commit', 'problem_statement')}


def redact(value, secrets: list[str]):
    if isinstance(value, dict):
        return {
            key: '<REDACTED>' if key.lower() in (
                'api_key', 'authorization', 'access_token', 'refresh_token', 'password',
            ) else redact(item, secrets)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact(item, secrets) for item in value]
    if isinstance(value, str):
        for secret in secrets:
            if secret:
                value = value.replace(secret, '<REDACTED>')
    return value


def prediction(instance_id: str, model: str, patch: str) -> dict:
    return {'instance_id': instance_id, 'model_name_or_path': model, 'model_patch': patch}
