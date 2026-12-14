# Builds the release archives of the optional 3D site model engine (not part of
# the AoT image). From the repository root, with BuildKit:
#
#   docker build --platform linux/arm64 --build-arg JOBS=3 \
#       --output .local/scratch/engine-release install/site_model_engine
FROM debian:trixie AS build
COPY build.sh /build/
RUN sh /build/build.sh deps
COPY Dockerfile openmvs-2.4.0.patch /build/
ARG JOBS=3
RUN JOBS=$JOBS sh /build/build.sh build

FROM scratch
COPY --from=build /out/ /
