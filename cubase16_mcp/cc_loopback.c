#include <CoreFoundation/CoreFoundation.h>
#include <CoreMIDI/CoreMIDI.h>
#include <stdio.h>
#include <string.h>

static void capture(const MIDIPacketList *packets, void *context, void *connection) {
    (void)context;
    (void)connection;
    const MIDIPacket *packet = &packets->packet[0];
    for (unsigned int i = 0; i < packets->numPackets; ++i) {
        unsigned int status = 0;
        unsigned int controller = 0;
        int needs_value = 0;
        for (unsigned int j = 0; j < packet->length; ++j) {
            const unsigned int byte = packet->data[j];
            if (byte >= 0xf8) continue;
            if (byte >= 0x80) {
                status = byte;
                needs_value = 0;
            } else if ((status & 0xf0) == 0xb0) {
                if (needs_value) {
                    printf("RECEIVED %u %u %u\n", status & 0x0f, controller, byte);
                    fflush(stdout);
                } else {
                    controller = byte;
                }
                needs_value = !needs_value;
            }
        }
        packet = MIDIPacketNext(packet);
    }
}

int main(void) {
    MIDIClientRef client = 0;
    MIDIEndpointRef source = 0;
    MIDIEndpointRef sink = 0;
    OSStatus error = MIDIClientCreate(CFSTR("MCP CC test"), NULL, NULL, &client);
    if (error == noErr) error = MIDISourceCreate(client, CFSTR("MCP Test CC In"), &source);
    if (error == noErr) error = MIDIDestinationCreate(client, CFSTR("MCP Test CC Out"), capture, NULL, &sink);
    if (error != noErr) {
        fprintf(stderr, "CoreMIDI could not create the temporary test ports: %d\n", error);
        if (client) MIDIClientDispose(client);
        return 1;
    }
    printf("READY MCP Test CC In / MCP Test CC Out\n");
    fflush(stdout);
    char command[128];
    while (fgets(command, sizeof(command), stdin) != NULL) {
        unsigned int channel = 0, cc = 0, value = 0;
        if (strcmp(command, "quit\n") == 0) break;
        if (sscanf(command, "cc %u %u %u", &channel, &cc, &value) != 3 ||
            channel > 15 || cc > 127 || value > 127) {
            fprintf(stderr, "Expected cc <zero-based channel> <controller> <value>\n");
            continue;
        }
        MIDIPacketList packets;
        MIDIPacket *packet = MIDIPacketListInit(&packets);
        const Byte message[3] = {(Byte)(0xb0 | channel), (Byte)cc, (Byte)value};
        if (MIDIPacketListAdd(&packets, sizeof(packets), packet, 0, sizeof(message), message) == NULL) return 2;
        error = MIDIReceived(source, &packets);
        printf("SENT %u %u %u %d\n", channel, cc, value, error);
        fflush(stdout);
    }
    MIDIEndpointDispose(sink);
    MIDIEndpointDispose(source);
    MIDIClientDispose(client);
    return 0;
}
