def create_admin(client, payload):
    """Provision a trusted administrator directly, then exercise real sign-in."""
    client.app.state.auth_store.create_user(**payload)
    return client.post("/api/v1/auth/login", json={
        "email": payload["email"], "password": payload["password"],
    })
