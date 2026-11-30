# Remote access

This page explains how to reach T3 Boat from a Mac, phone or browser: T3 Connect first, or a direct SSH route.

AI installer: follow [Connect your devices](ai-install.md#connect-your-devices) before offering either route.

## T3 Connect

For a remote server, use T3 Connect. Link the container to the T3 Connect account you want to use on every device:

```sh
docker exec -it t3-boat t3 connect --headless
```

Open the browser URL it prints, sign in and approve the displayed code. Between tasks, restart the container to apply the link, then check it:

```sh
docker restart t3-boat
docker exec t3-boat t3 connect status --base-dir /data/.t3
```

On each Mac, phone or browser, sign in to the same T3 Connect account and select this environment. The server and container must stay running. This route needs no public port, SSH tunnel or localhost pairing link.

## Use a direct SSH route instead of T3 Connect

On the client computer, start the port forward and keep this command running:

```sh
ssh -N -L 127.0.0.1:3773:127.0.0.1:3773 -o ExitOnForwardFailure=yes USER@SERVER
```

Only after that command remains running without an error, create a pairing link on the server:

```sh
docker exec -it t3-boat t3 auth pairing create --ttl 5m --base-url http://127.0.0.1:3773
```


Open the URL on that client, or paste it into **Settings → Environments → Add environment → Remote link**. Issue a fresh link for each client.
