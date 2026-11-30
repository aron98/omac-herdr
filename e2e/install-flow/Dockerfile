# A fresh Linux machine for the install-flow test: no omac, no omac-herdr. herdr and Herdr Core
# are installed (the user would have them); the TNG installer brings omac and the harnesses.
FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
      openssh-server sudo python3 curl git ca-certificates procps less jq \
      bubblewrap libsecret-1-0 libnotify-bin xz-utils unzip diffutils \
    && rm -rf /var/lib/apt/lists/* && mkdir -p /run/sshd
RUN useradd -m -s /bin/bash dev && mkdir -p /home/dev/.ssh /home/dev/work/repo \
    && echo 'dev ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/dev
COPY e2e/authorized_keys /home/dev/.ssh/authorized_keys
COPY e2e/bin/herdr /usr/local/bin/herdr
COPY e2e/fixtures /opt/fixtures
RUN chmod -R a+rX /opt/fixtures && chown -R dev:dev /home/dev && chmod 700 /home/dev/.ssh \
    && cd /home/dev/work/repo && echo https://example.org > .fake-url && chown dev:dev .fake-url \
    && su dev -c 'git init -q && git -c user.name=dev -c user.email=dev@example.invalid commit -q --allow-empty -m init'
RUN su dev -c 'curl -fsSL https://releases.herdr.dev/core/install.sh | sh' \
    && ln -sf "$(su dev -c 'command -v hc || ls ~/.local/bin/hc')" /usr/local/bin/hc && hc --version
RUN printf 'PasswordAuthentication no\nPermitRootLogin no\n' >> /etc/ssh/sshd_config
EXPOSE 22
CMD ["/usr/sbin/sshd", "-D", "-e"]
