# Kaithem MIDI input support

MIDI is not monitored globally. Nothing listens to a MIDI device
until a Chandler group opts in.

## Chandler groups

In a group's settings:

- **Enable MIDI** creates that group's own JACK MIDI client, named
  deterministically from the group name: `KaithemMidi_<group name>`.
- **Connect to MIDI Source** connects that client to one JACK MIDI
  output port. Type the full port name (the datalist suggests the
  ports JACK can currently see; the about page lists them too),
  e.g. `MyController:midi_out`. The connection is remade if the
  source appears later or JACK restarts.

MIDI events carry no source information. They are available in cue
rules in the usual form:

- `midi.note:<channel>.<note>` — note name (`C4`) or number (`60`)
- `midi.noteoff:<channel>.<note>`
- `midi.cc:<channel>.<controller>`
- `midi.pitch:<channel>`

For example `midi.note:1.C4` matches middle C on channel 1.

## For developers

Other Kaithem code can use
`kaithem.src.midilistener.MidiListener` directly: it owns one
`jack_midi_dump` subprocess and delivers parsed events to a callback
as `(kind, channel, first_byte, second_byte)` tuples, where kind is
`noteon`, `noteoff`, `cc`, or `pitch`. There are no `/midi/...`
message bus topics and no MIDI tag points.

`kaithem.api.midi.list_midi_inputs()` returns the raw JACK MIDI
output port names available to connect to.
