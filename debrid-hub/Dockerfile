# syntax=docker/dockerfile:1
FROM python:3.12-slim

# Docker Hub/GHCR don't read an icon from the image itself -- they pull it from
# the linked repo's social preview / avatar. Logo lives at docs/assets/logo.png.
LABEL org.opencontainers.image.title="Debrid Hub" \
      org.opencontainers.image.description="Aggregate direct download links across debrid services (Real-Debrid, AllDebrid, TorBox) for JDownloader2." \
      org.opencontainers.image.source="https://github.com/ferrandj/debrid-hub"

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app

# Offline translation of summaries (OPUS-MT by the Helsinki-NLP group, CC-BY 4.0), pinned and
# checked (755: the folders get the same mode, any user must be able to read them).
# Before the app so that an app change does not download them again.
ADD --chmod=755 --checksum=sha256:e8f65078dc16af2996ff74cbc4c9b8885c4c4bd0f92d727d9f7bdf4ac32871a8 \
  https://huggingface.co/craftwise/ct2-opus-mt-tc-big-en-fr-int8/resolve/5a4bdbbc160d8e18c10e69109e990817f1177e33/model.bin /opt/models/en-fr/
ADD --chmod=755 --checksum=sha256:8f6496adfc930cbfecbe8281112197705c488fab47d34b4829b06d7f478909af \
  https://huggingface.co/craftwise/ct2-opus-mt-tc-big-en-fr-int8/resolve/5a4bdbbc160d8e18c10e69109e990817f1177e33/config.json /opt/models/en-fr/
ADD --chmod=755 --checksum=sha256:f3c2304ee3eaec82e2da0de98e602bca4a0f4e108c3b204983ba14ac7bae7603 \
  https://huggingface.co/craftwise/ct2-opus-mt-tc-big-en-fr-int8/resolve/5a4bdbbc160d8e18c10e69109e990817f1177e33/shared_vocabulary.json /opt/models/en-fr/
ADD --chmod=755 --checksum=sha256:18bb5a422a53a0bd699b005c8086cbd58a85c4be427fd57ca687c958588edcc9 \
  https://huggingface.co/craftwise/ct2-opus-mt-tc-big-en-fr-int8/resolve/5a4bdbbc160d8e18c10e69109e990817f1177e33/source.spm /opt/models/en-fr/
ADD --chmod=755 --checksum=sha256:6437b5600d2ae14888939e589773b09bc667c77e81326e20e3f57698a4078593 \
  https://huggingface.co/craftwise/ct2-opus-mt-tc-big-en-fr-int8/resolve/5a4bdbbc160d8e18c10e69109e990817f1177e33/target.spm /opt/models/en-fr/
ADD --chmod=755 --checksum=sha256:8c4115cf1cdd42e94bbef45363ef2a18c3214b776b0c4ccf288185d825c97070 \
  https://huggingface.co/craftwise/ct2-opus-mt-tc-big-fr-en-int8/resolve/dacec816e21bc762da8191f38e6b185d167e3722/model.bin /opt/models/fr-en/
ADD --chmod=755 --checksum=sha256:8f6496adfc930cbfecbe8281112197705c488fab47d34b4829b06d7f478909af \
  https://huggingface.co/craftwise/ct2-opus-mt-tc-big-fr-en-int8/resolve/dacec816e21bc762da8191f38e6b185d167e3722/config.json /opt/models/fr-en/
ADD --chmod=755 --checksum=sha256:f3c2304ee3eaec82e2da0de98e602bca4a0f4e108c3b204983ba14ac7bae7603 \
  https://huggingface.co/craftwise/ct2-opus-mt-tc-big-fr-en-int8/resolve/dacec816e21bc762da8191f38e6b185d167e3722/shared_vocabulary.json /opt/models/fr-en/
ADD --chmod=755 --checksum=sha256:622a0fef37ea7c6d7cd4a6530c2279d4688987c5417bba26fba9ae416f8b7758 \
  https://huggingface.co/craftwise/ct2-opus-mt-tc-big-fr-en-int8/resolve/dacec816e21bc762da8191f38e6b185d167e3722/source.spm /opt/models/fr-en/
ADD --chmod=755 --checksum=sha256:69e8272c2d215294ae2e19c6fcef39fc26b386fcf64cd07f376b965740c80592 \
  https://huggingface.co/craftwise/ct2-opus-mt-tc-big-fr-en-int8/resolve/dacec816e21bc762da8191f38e6b185d167e3722/target.spm /opt/models/fr-en/

COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install ".[translate]"

EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health').status==200 else 1)"

CMD ["debrid-hub", "serve", "--host", "0.0.0.0", "--port", "8080"]
