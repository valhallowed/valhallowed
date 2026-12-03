# Debian as it was when the pinned base image was built, for every VHD image built
# on Debian (docker-bake.hcl hands it to them as the "vhd-debian" context). The image
# names that snapshot in its own sources, so every package an image pins stays
# installable, and nothing an image installs moves until this base image does. A
# snapshot's Release files expire; their signatures are still checked.
FROM debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0
RUN sources=/etc/apt/sources.list.d/debian.sources \
 && sed -i -e '/^URIs: /d' -e 's|^# \(http://snapshot\.debian\.org/archive/.*\)$|URIs: \1|' "$sources" \
 && [ "$(grep -c '^URIs: http://snapshot\.debian\.org/' "$sources")" -eq 2 ] \
 && printf 'Acquire::Check-Valid-Until "false";\nAcquire::Retries "5";\n' > /etc/apt/apt.conf.d/80snapshot
