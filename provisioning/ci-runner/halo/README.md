# Two isolated firmware workers on Halo

Use the existing rootless Podman user manager with lingering enabled. Each
worker has a separate named volume for its registration, tools and caches.
Each can use up to four CPUs and 3 GiB RAM, with low CPU priority, zero swap
allowance, no GPU, no host mounts or sockets and no published ports.

The HAPSIC repository is public. Require `all_external_contributors` approval
before registration. Review the full proposed workflow before approving
outside contributions. Fork jobs run on hosted Ubuntu. Persistent runners
remain a trust boundary even with this policy. See the
[GitHub guidance](https://docs.github.com/en/actions/reference/security/secure-use#hardening-for-self-hosted-runners).

## Install

1. Check available CPU, memory, disk, production health and current registrations.
   Allow for both workers under load. Use a separate host or guest if untrusted
   code must run. Keep the existing VM and all other registrations intact.
2. Transfer only this directory to the operator account. From it, build with
   `podman build --pull=never -t localhost/hapsic-build:2.338.2-3 .` after
   obtaining the pinned Ubuntu image. The image verifies the Linux x64 archive
   from the [official runner release](https://github.com/actions/runner/releases/tag/v2.338.2).
3. Install `hapsic-build.container` under `~/.config/containers/systemd`.
   For the second unit use `hapsic-build-2.container`, set
   `ContainerName=hapsic-build-2` and use `Volume=hapsic-build-2-state:/home/runner`.
   Do not share a volume or replace an existing registration. Run
   `systemctl --user daemon-reload` and inspect both generated units before
   starting them.
4. Use the following command on the host for each pair of volume and runner
   name. Use `check` first, then `register` only on a fresh volume. Supply
   the short-lived repository registration token on standard input through
   SSH from a trusted operator session. Never put an account token on Halo.

```bash
volume=hapsic-build-state
name=halo-hapsic-build
# Second worker uses hapsic-build-2-state and halo-hapsic-build-2.
mode=check
podman run --rm -i --pull=never --read-only --security-opt=no-new-privileges \
  --cap-drop=all --cap-add=NET_ADMIN,SETUID,SETGID,SETPCAP \
  --network=slirp4netns:allow_host_loopback=false,enable_ipv6=false,mtu=1500 \
  --dns=10.0.2.3 --dns-search=. --memory=3g --memory-swap=3g --cpus=4 \
  --pids-limit=384 --volume "$volume:/home/runner" \
  localhost/hapsic-build:2.338.2-3 "$mode" "$name"
```

5. Start the two services with
   `systemctl --user start hapsic-build.service hapsic-build-2.service`.
   Check both listeners in GitHub. Verify their running processes with
   `podman top hapsic-build user capbnd comm` and the equivalent command for
   the second worker. All runner processes must show user `runner` and
   bounding capabilities `none`. Check the resource limits, inference health
   and a real workflow with four successful builds before accepting the pool.

## Availability and network

The trusted image installs an outbound filter inside its own network namespace.
Only loopback, the DNS forwarder and public IPv4 HTTPS are permitted. The
entrypoint drops all capabilities before loading anything from the writable
runner volume. The 1500-byte MTU avoids stalled large transfers. Rejecting
HTTP immediately prevents PlatformIO connectivity probes from waiting through
multiple TCP timeouts. Do not disable certificate verification.

Each user service restarts after ten seconds on a listener exit. Verify recovery
by stopping only one idle container and observing a new listener while the
other remains available. Use `systemctl --user stop` for planned maintenance.
A failed in-progress job needs a rerun. Both workers share the physical host.
For a host outage use the [VM fallback](../README.md#routing-and-recovery).
After suspected compromise, revoke the affected registration and rebuild
with clean state before allowing another job.
