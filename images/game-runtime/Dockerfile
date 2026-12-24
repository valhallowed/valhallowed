# The game runtime: the supervisor, BepInEx and the plugin on a pinned base
# (G16), the snapshot Debian of images/debian. The plugin is built here against
# the dedicated server's own assemblies: a build stage downloads the server and
# keeps only those. SteamCMD and the server download into /data at first start,
# so no Valve or Iron Gate file is in any image.

# SteamCMD, for the plugin build and for scripts/game-build.sh, which asks Steam
# for the dedicated server's current build.
FROM vhd-debian AS steamcmd
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates=20250419+deb13u1 \
      lib32gcc-s1=14.2.0-19 \
 && rm -rf /var/lib/apt/lists/*
# SteamCMD updates itself on its first run, so the tarball has no version to pin.
ADD https://steamcdn-a.akamaihd.net/client/installer/steamcmd_linux.tar.gz /tmp/steamcmd.tar.gz
RUN mkdir /steamcmd && tar -xzf /tmp/steamcmd.tar.gz -C /steamcmd && rm /tmp/steamcmd.tar.gz

# The game build GAME_BUILD names, downloaded to take its assemblies and
# discarded in the same step: the layer holds only the assemblies and the build
# id, and a local builder reuses it exactly while the build is unchanged (CI
# keeps no cache of it: see ci.yml). SteamCMD's exit code is unreliable on a
# first run, so success is the app manifest it writes, marked fully installed,
# and a failed attempt is retried.
FROM steamcmd AS game
ARG GAME_BUILD
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
RUN if [[ ! $GAME_BUILD =~ ^[0-9]+$ ]]; then \
      echo "GAME_BUILD must be the dedicated server's build id; scripts/game-build.sh prints it" >&2; exit 1; \
    fi \
 && manifest=/server/steamapps/appmanifest_896660.acf \
 && installed() { grep -qE '^[[:space:]]*"StateFlags"[[:space:]]+"4"' "$manifest" 2>/dev/null; } \
 && for attempt in 1 2 3; do \
      timeout -k 30 1200 /steamcmd/steamcmd.sh +force_install_dir /server +login anonymous +app_update 896660 validate +quit || true; \
      installed && break; \
      echo "steamcmd attempt $attempt failed" >&2; \
    done \
 && installed \
 && mkdir /refs \
 && cp /server/valheim_server_Data/Managed/{assembly_valheim,UnityEngine,UnityEngine.CoreModule}.dll /refs/ \
 && sed -n 's/^[[:space:]]*"buildid"[[:space:]]*"\([0-9]*\)".*/\1/p' "$manifest" > /refs/game-build \
 && if [[ $(</refs/game-build) != "$GAME_BUILD" ]]; then \
      echo "Steam served build $(</refs/game-build), not GAME_BUILD $GAME_BUILD; build again" >&2; exit 1; \
    fi \
 && rm -rf /server /steamcmd /root/Steam /root/.steam /root/.local/share/Steam

FROM busybox:1.38.0@sha256:850f8d5ddea5167d5818f023fbbf809d9dcffc9d3c844e597e26b27b401ab7d5 AS bepinex
# scripts/check-upstream.sh reports a newer pack.
ARG BEPINEX_PACK_VERSION=5.4.2360
ADD --checksum=sha256:6bca77b1016acfe0ffaebb6534c84b12ae8d12e5a96abbf59ec6e4526204fc6f \
    https://thunderstore.io/package/download/denikson/BepInExPack_Valheim/${BEPINEX_PACK_VERSION}/ /tmp/bepinex.zip
RUN mkdir /bepinex && unzip -q /tmp/bepinex.zip -d /bepinex

# An LTS release; scripts/check-upstream.sh reports a newer one. A new major
# version moves with the TargetFramework of plugin/test and of refcheck.
FROM mcr.microsoft.com/dotnet/sdk:10.0@sha256:20ea3ff66cb468380b277c332b64cf816a385e44179a11f43fbd9385de4b0f60 AS build
ARG VHD_BUILD=dev
WORKDIR /src
COPY plugin/ ./
COPY --from=game /refs/*.dll /refs/game/
COPY --from=bepinex /bepinex/BepInExPack_Valheim/BepInEx/core/BepInEx.dll /refs/bepinex/
RUN dotnet build Valhallowed.Plugin.csproj --nologo -c Release -o /out \
      -p:GameManaged=/refs/game -p:BepInExCore=/refs/bepinex -p:VhdBuild="$VHD_BUILD"

# The plugin may reference only these assemblies. Adding one is a change here.
# Its telemetry must write the batch the B2 example holds, and its map export
# the files the B5 example and the raster beside it hold; scripts/check-schema.sh
# validates the examples against their contracts.
FROM build AS check
COPY images/game-runtime/refcheck/ /refcheck/
RUN dotnet run --project /refcheck -c Release -- /out/Valhallowed.Plugin.dll \
      netstandard BepInEx assembly_valheim UnityEngine UnityEngine.CoreModule
COPY contracts/examples/valid/intake.events-plugin.json contracts/examples/valid/plugin.map-export-synthetic.* /contract/
RUN dotnet run --project /src/test -c Release -- /contract/intake.events-plugin.json /contract/plugin.map-export-synthetic.json

# The plugin and the game build it was compiled against: the bake target
# "plugin" exports these files, and the runtime below carries the DLL.
FROM scratch AS plugin
COPY --from=check /out/Valhallowed.Plugin.dll /
COPY --from=game /refs/game-build /

FROM vhd-debian AS runtime
# The game build the plugin was compiled against, which the game stage checked
# Steam served. A release names it.
ARG GAME_BUILD
LABEL com.valhallowed.game-build=$GAME_BUILD
# lib32gcc-s1 for SteamCMD, which is 32-bit; libatomic1 and the PulseAudio
# libraries for the server's PlayFab library, which it loads at start; tini reaps
# the processes SteamCMD leaves behind; Python and jsonschema for the supervisor.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates=20250419+deb13u1 \
      lib32gcc-s1=14.2.0-19 \
      libatomic1=14.2.0-19 \
      libpulse0=17.0+dfsg1-2+b1 \
      libpulse-mainloop-glib0=17.0+dfsg1-2+b1 \
      python3=3.13.5-1 \
      python3-jsonschema=4.19.2-6 \
      tini=0.19.0-3+b8 \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --system --uid 10001 --user-group --home-dir /data --shell /usr/sbin/nologin vhd \
 && mkdir -p /data /logs /run/vhd /opt/vhd/licenses \
 && chown vhd:vhd /data /logs /run/vhd
COPY --from=bepinex /bepinex/BepInExPack_Valheim/BepInEx/ /opt/vhd/bepinex/BepInEx/
COPY --from=bepinex /bepinex/BepInExPack_Valheim/doorstop_libs/libdoorstop_x64.so /opt/vhd/bepinex/doorstop_libs/
# The pack's licenses. A new BEPINEX_PACK_VERSION moves the BepInEx commit,
# DOORSTOP_VERSION and NOTICE with it; a checksum moves only when its text does.
# The RUN above makes their directory: ADD would give one it creates the files'
# mode, which no one could traverse.
ARG DOORSTOP_VERSION=4.6.0
ADD --checksum=sha256:e6e534ef6f4347b6449407ee046a3d09cb0174c6f688c996ad0bed94b74b3933 --chmod=0644 \
    https://raw.githubusercontent.com/AzumattDev/BepInEx/b89fcc8ecbec7e07cd37b67315b932506084e8b4/LICENSE \
    /opt/vhd/licenses/BepInEx-LICENSE
ADD --checksum=sha256:7e54ab4766ef78637a05fb3454663a66de6bb960dbd4c7088890ed76b0844f36 --chmod=0644 \
    https://raw.githubusercontent.com/BepInEx/HarmonyX/217cc408cc3909ee67c727a2d782bede84f6c2b1/LICENSE \
    /opt/vhd/licenses/HarmonyX-LICENSE
ADD --checksum=sha256:0b64833222e3c6a426ad29362d26334619fe02eaf2b89ea9c37805521896c920 --chmod=0644 \
    https://raw.githubusercontent.com/MonoMod/MonoMod/164dd5bcb54675e2d4263785d758995cd0c2ad87/LICENSE \
    /opt/vhd/licenses/MonoMod-LICENSE
ADD --checksum=sha256:13d58ecbed676511c0c4c4009bff107025e50007ff5e7901dc562700ec62509e --chmod=0644 \
    https://raw.githubusercontent.com/jbevain/cecil/882ca5eedda1e62eb41bd5869aeb15d8f1538e51/LICENSE.txt \
    /opt/vhd/licenses/Mono.Cecil-LICENSE
ADD --checksum=sha256:20c17d8b8c48a600800dfd14f95d5cb9ff47066a9641ddeab48dc54aec96e331 --chmod=0644 \
    https://raw.githubusercontent.com/NeighTools/UnityDoorstop/v${DOORSTOP_VERSION}/LICENSE \
    /opt/vhd/licenses/UnityDoorstop-LICENSE
COPY images/game-runtime/NOTICE /opt/vhd/licenses/NOTICE
COPY --from=check /out/Valhallowed.Plugin.dll /opt/vhd/plugin/
COPY contracts/*.schema.json /opt/vhd/contracts/
COPY schema/*.schema.json /opt/vhd/schema/
COPY runtime/src/vhd_runtime/ /opt/vhd/runtime/vhd_runtime/
ENV PYTHONPATH=/opt/vhd/runtime PYTHONDONTWRITEBYTECODE=1
USER vhd
WORKDIR /data
ENTRYPOINT ["tini", "--", "python3", "-m", "vhd_runtime"]
