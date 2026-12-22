# Private VPN

Use VPN mode when the MCP client itself can reach your computer over a private network. Hosted connectors such as Claude and ChatGPT connect from the provider's servers. For those clients, use the [fixed HTTPS URL](../README.md#quick-start-with-a-fixed-url).

## Tailscale

```sh
agent-remote serve --vpn tailscale
```

This looks up the computer's IPv4 address with [`tailscale ip -4`](https://tailscale.com/docs/reference/tailscale-cli).

## Nebula, WireGuard and other VPNs

Use the address assigned to the computer's VPN interface. Replace the example address below.

```sh
agent-remote serve --vpn 192.168.100.23
```

## Connect

Use the printed URL and the [read-only key](oauth.md#api-keys). For control, add `--allow-control` and use the corresponding key. VPN mode never starts a public tunnel.

The server accepts private IPv4, shared CGNAT and IPv6 ULA addresses. It cannot distinguish a LAN address from a VPN address. Check the interface and restrict access to trusted peers in the VPN or host firewall.

[Quick start](../README.md) · [Troubleshooting](troubleshooting.md)
