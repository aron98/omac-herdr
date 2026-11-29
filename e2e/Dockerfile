# Build from the repo root: docker build -f e2e/Dockerfile -t omac-herdr-e2e .
FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
      bubblewrap openssh-server python3 curl git ca-certificates procps less \
    && rm -rf /var/lib/apt/lists/* && mkdir -p /run/sshd
RUN useradd -m -s /bin/bash dev && mkdir -p /home/dev/.ssh /home/dev/work/repo
COPY e2e/authorized_keys /home/dev/.ssh/authorized_keys
COPY e2e/bin/herdr e2e/bin/omac e2e/fixtures/claude /usr/local/bin/
# The plugin lives root-owned outside any workdir (SPEC S3).
COPY herdr-plugin.toml /opt/omac-herdr/
COPY plugin /opt/omac-herdr/plugin
COPY relay /opt/omac-herdr/relay
COPY skill /opt/omac-herdr/skill
COPY e2e/fixtures/approve-me /opt/fixtures/approve-me
COPY e2e/fixtures/orchestrate-parent.sh /opt/fixtures/orchestrate-parent.sh
RUN chmod -R a+rX /opt/omac-herdr && chown -R dev:dev /home/dev && chmod 700 /home/dev/.ssh \
    && cd /home/dev/work/repo \
    && echo https://example.org > .fake-url && chown dev:dev .fake-url \
    && su dev -c 'git init -q && git -c user.name=dev -c user.email=dev@example.invalid commit -q --allow-empty -m init'
# Herdr Core for the remote-machine scenarios (the official installer checks the download's hash).
RUN su dev -c 'curl -fsSL https://releases.herdr.dev/core/install.sh | sh' \
    && ln -sf "$(su dev -c 'command -v hc || ls ~/.local/bin/hc')" /usr/local/bin/hc && hc --version
RUN printf 'PasswordAuthentication no\nPermitRootLogin no\n' >> /etc/ssh/sshd_config
EXPOSE 22
CMD ["/usr/sbin/sshd", "-D", "-e"]
