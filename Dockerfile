# Ainulindale: gluetun + slskd + Explo discovery in one container.
# slskd and Explo are fetched at runtime (see start.sh); bump these to update.
FROM qmcgaw/gluetun:v3.41.3

ENV SLSKD_VERSION=0.26.2 \
    EXPLO_VERSION=v1.2.0 \
    HTTP_CONTROL_SERVER_LOG=off \
    SHELL=/bin/bash \
    SLSKD_APP_DIR=/config/slskd \
    SLSKD_DOWNLOADS_DIR=/music/slskd \
    SLSKD_INCOMPLETE_DIR=/music/slskd/incomplete \
    SLSKD_REMOTE_CONFIGURATION=true \
    SLSKD_VPN=true \
    # rescan shares daily, so moved/pruned files stop being offered and new ones are
    SLSKD_SHARE_CACHE_RETENTION=1440 \
    # yt-dlp cookies for Explo's YouTube fallback; outside Explo's folder, which is replaced on upgrades
    COOKIES_PATH=/config/explo/cookies.txt \
    SLSKD_VPN_GLUETUN_URL=http://localhost:8000 \
    SLSKD_URL=http://localhost:5030 \
    SLSKD_DIR=/music/slskd/ \
    DOWNLOAD_DIR=/music/explo/ \
    WEB_DATA_PATH=/config/explo \
    WEB_ENV_PATH=/config/explo/.env \
    DOTNET_BUNDLE_EXTRACT_BASE_DIR=/tmp/dotnet \
    # slskd is a Web SDK app, so it defaults to Server GC (heaps sized for a busy server); one user needs workstation GC
    DOTNET_gcServer=0 \
    DOTNET_GCConserveMemory=5 \
    # fixed choices the pipeline depends on, so an Unraid template only asks for your values
    VPN_SERVICE_PROVIDER=protonvpn \
    VPN_TYPE=wireguard \
    VPN_PORT_FORWARDING_PROVIDER=protonvpn \
    DISCOVERY_SERVICE=listenbrainz \
    LISTENBRAINZ_DISCOVERY=playlist \
    EXPLO_SYSTEM=subsonic \
    PLAYLISTNAME_FORMAT=week \
    USE_SUBDIRECTORY=true \
    SLSKD_MIGRATE_DOWNLOADS=true \
    TRACK_EXTENSION=mp3 \
    SLEEP=2 \
    # defaults you may override
    DOWNLOAD_SERVICES=slskd,youtube \
    EXTENSIONS=flac,wav,mp3 \
    MIN_BITRATE=320 \
    MIN_BIT_DEPTH=16

# runtime for slskd (.NET, musl build), Explo (glibc Go binary + ffmpeg + ytmusicapi) and the scripts
RUN apk add --no-cache bash jq unzip tini su-exec tzdata python3 py3-pip ffmpeg gcompat icu-libs libstdc++ libgcc \
 && pip install --no-cache-dir --break-system-packages ytmusicapi \
 && rm -rf /gluetun && ln -s /config/gluetun /gluetun

COPY start.sh discovery/discover.py slskd/healthcheck.sh slskd/slskd.yml ui/ui.py ui/index.html /ainulindale/
RUN chmod +x /ainulindale/*.sh

VOLUME /config
EXPOSE 5030 7288 7289
HEALTHCHECK --interval=60s --timeout=20s --start-period=5m --retries=3 \
  CMD /gluetun-entrypoint healthcheck && wget -q -T 5 -O /dev/null http://localhost:5030/health
ENTRYPOINT ["/sbin/tini", "-g", "--", "/ainulindale/start.sh"]
