# Sysible Visualizer — the SLOP activity & log console.
FROM python:3.12-slim

# Non-root runtime user. Everything Visualizer SHOWS is fetched live from the app
# that owns it and stored nowhere. It owns exactly one thing — the architecture
# diagrams people draw, which have no upstream to be re-fetched from — and /data
# is where those live.
RUN useradd --system --uid 10073 --home-dir /app --shell /usr/sbin/nologin visualizer
# Created and owned HERE rather than left to the volume mount. A named volume
# inherits the image's ownership of its mountpoint on first use; without this it
# would be created root-owned and the non-root process could not write to it —
# which surfaces as diagrams silently failing to save, not as a startup error.
RUN mkdir -p /data && chown visualizer:visualizer /data
VOLUME ["/data"]
WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY backend /app/backend
RUN chown -R visualizer:visualizer /app
USER visualizer

EXPOSE 8080
# TLS is terminated by the SLOP gateway; the app serves plain HTTP on 8080 inside
# the private network.
CMD ["uvicorn", "backend.app:app", "--host", "0.0.0.0", "--port", "8080", "--proxy-headers"]

# WHICH COMMIT THIS IMAGE WAS BUILT FROM.
#
# Three rounds of "is this my browser, my server, or your code?" came down to
# having no way to see what a container was actually running: the console is
# server-rendered, so a stale image and a fresh one are indistinguishable from
# the outside. The console shows this in its footer.
#
# Last in the file deliberately — changing it rebuilds one ENV layer rather
# than invalidating the COPY above and reinstalling every dependency.
ARG SYSIBLE_REV=""
ENV SYSIBLE_REV=$SYSIBLE_REV
