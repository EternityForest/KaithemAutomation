
#!/bin/bash

# If you are looking at this to manually install,
# You probably also want to run debian_setup_dependencies.sh first


# network-manager has nmcli needed to get wifi status
# libnss-mdns is needed to get .local even with dicker host netwowking apparently
# ffmpeg used by chandler to inspect media metadata
# rsync needed for the build, it's also just incredibly common so we might as well leave it
# jack-example-tools is needed for jack_midi_dump that we use for midi input
# brightnessctl is needed for onboard led control
# podman is here for future expansion, to allow container plugins without
# having to reload the OCI cache layer for all these base utils.
# lsp-plugins-lv2 is needed for future convolution reverb support
# libportaudio2 is needed by the voice agent for microphone capture
apt install -y python3 mpv python3-gst-1.0  gstreamer1.0-plugins-good \
gstreamer1.0-plugins-bad gstreamer1.0-tools swh-plugins tap-plugins \
caps gstreamer1.0-plugins-ugly \
x42-plugins gstreamer1.0-vaapi gstreamer1.0-pipewire \
pipewire-jack gir1.2-gtk-3.0 \
python3-venv gstreamer1.0-libav network-manager libnss-mdns ffmpeg rsync \
libjack-jackd2-0 jack-example-tools brightnessctl podman \
lsp-plugins-lv2 bluez libportaudio2 \
liblilv-0-0 libopus0

