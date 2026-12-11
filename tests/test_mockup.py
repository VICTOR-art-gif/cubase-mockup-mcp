"""Synthetic fixtures for testing without a Cubase or sampler installation."""
import tempfile
import unittest
import zipfile
from pathlib import Path
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from cubase16_mcp.musicxml import read_musicxml

SCORE = """<score-partwise version="4.0">
<work><work-title>Example</work-title></work>
<part-list><score-part id="P1"><part-name>Flute</part-name></score-part></part-list>
<part id="P1"><measure number="1">
 <attributes><divisions>1</divisions><time><beats>4</beats><beat-type>4</beat-type></time></attributes>
 <direction><sound tempo="96"/></direction>
 <note><pitch><step>C</step><octave>4</octave></pitch><duration>1</duration>
  <notations><articulations><staccato/></articulations></notations></note>
 <note><chord/><pitch><step>E</step><octave>4</octave></pitch><duration>1</duration></note>
 <note><pitch><step>D</step><octave>4</octave></pitch><duration>1</duration>
  <notations><slur type="start" number="1"/></notations></note>
 <note><pitch><step>F</step><octave>4</octave></pitch><duration>1</duration>
  <notations><slur type="stop" number="1"/></notations></note>
 <note><rest/><duration>1</duration></note>
</measure><measure number="2">
 <attributes><time><beats>3</beats><beat-type>4</beat-type></time></attributes>
 <direction><sound tempo="88"/></direction>
 <note><pitch><step>G</step><octave>4</octave></pitch><duration>3</duration>
  <notations><articulations><tenuto/></articulations></notations></note>
</measure></part>
</score-partwise>"""

TEMPLATE = """<tracklist2><list name="track" type="obj">
 <obj class="MInstrumentTrackEvent" ID="1">
  <obj class="MListNode" name="Node" ID="2">
   <string name="Name" value="Flute 1"/><member name="Domain"><int name="Type" value="0"/></member>
   <list name="Events" type="obj"/>
  </obj>
  <obj class="MInstrumentTrack" name="Track Device" ID="3">
   <int name="IMapState" value="1"/>
   <obj class="PInstrumentMap" name="InstrumentMap" ID="4">
    <string name="name" value="Synthetic attribute map"/>
    <member name="slotvisuals"><list name="obj" type="obj">
     <obj class="USlotVisuals" ID="5"><int name="articulationtype" value="0"/>
      <string name="text" value="Staccato"/><string name="techniqueID" value="pt.staccato"/>
      <string name="ptaID" value="pta.staccato"/></obj>
     <obj class="USlotVisuals" ID="6"><int name="articulationtype" value="0"/>
      <string name="text" value="Legato start"/><string name="techniqueID" value="pt.legatoStart"/>
      <string name="ptaID" value="pta.legatoStart"/></obj>
     <obj class="USlotVisuals" ID="7"><int name="articulationtype" value="0"/>
      <string name="text" value="Legato"/><string name="techniqueID" value="pt.legato"/>
      <string name="ptaID" value="pta.legato"/></obj>
    </list></member>
    <member name="slots"><list name="obj" type="obj">
     <obj class="PSoundSlot" ID="8"><obj class="PSlotMidiAction" name="action" ID="9"/>
      <string name="visualIndexes" value="0"/><member name="name"><string name="s" value="Staccato"/></member></obj>
     <obj class="PSoundSlot" ID="10"><obj class="PSlotMidiAction" name="action" ID="11"/>
      <string name="visualIndexes" value="1"/><member name="name"><string name="s" value="Legato start"/></member></obj>
     <obj class="PSoundSlot" ID="12"><obj class="PSlotMidiAction" name="action" ID="13">
       <int name="preDelayMs" value="75"/></obj>
      <string name="visualIndexes" value="2"/><member name="name"><string name="s" value="Legato"/></member></obj>
    </list></member>
   </obj>
  </obj>
 </obj>
</list></tracklist2>"""


class MockupTests(unittest.IsolatedAsyncioTestCase):
    def test_compressed_musicxml(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "score.mxl"
            with zipfile.ZipFile(path, "w") as file:
                file.writestr("META-INF/container.xml",
                              '<container><rootfiles><rootfile full-path="score.xml"/></rootfiles></container>')
                file.writestr("score.xml", SCORE)
            result = read_musicxml(path)
            self.assertEqual(len(result["parts"][0]["notes"]), 5)
            self.assertEqual(result["tempos"], [(0, 96), (4, 88)])

    async def test_mcp_archive_mockup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            score, template, output = [root / name for name in ("test.musicxml", "template.xml", "output.xml")]
            score.write_text(SCORE, encoding="utf-8")
            template.write_text(TEMPLATE, encoding="utf-8")
            intake = root / "page.png"
            intake.touch()
            command = StdioServerParameters(command=sys.executable, args=["-m", "cubase16_mcp.server"])
            async with stdio_client(command) as (read, write):
                async with ClientSession(read, write) as client:
                    await client.initialize()

                    async def call(name, **arguments):
                        response = await client.call_tool(name, arguments)
                        self.assertFalse(response.is_error, response.content)
                        return response.structured_content

                    photo = await call("mockup_inspect_score", source=str(intake))
                    self.assertEqual(photo["mode"], "transcription_needed")
                    info = await call("mockup_inspect_score", source=str(score))
                    self.assertEqual(info["meter"][1], {"tick": 1920, "numerator": 3, "denominator": 4})
                    self.assertEqual(info["parts"][0]["marks"]["staccato"], 2)
                    result = await call("mockup_prepare_archive", source=str(score), template=str(template),
                                        bindings=[{"part_id": "P1", "track": "Flute 1", "slots": {
                                            "staccato": "Staccato", "legato-first": "Legato start", "legato": "Legato"
                                        }}], output=str(output))
                    self.assertEqual(result["tracks"][0]["native_articulation_notes"], 4)
                    self.assertEqual(result["unmapped_articulations"][0]["mark"], "tenuto")
                    notes = (await call("archive_notes", source=str(output), track="Flute 1"))["notes"]
                    self.assertEqual([row["start"] for row in notes], ["0", "0", "480", "960", "1920"])
                    self.assertEqual(notes[0]["articulations"], notes[1]["articulations"])
                    self.assertIn("pt.legatoStart", notes[2]["articulations"])
                    self.assertIn("pt.legato", notes[3]["articulations"])
                    self.assertFalse((await call("archive_cc", source=str(output), track="Flute 1"))["events"])
                    slots = (await call("expression_map_inspect", source=str(output), track="Flute 1"))["slots"]
                    self.assertEqual(slots[2]["pre_delay_ms"], 75)
                    self.assertEqual(template.read_text(encoding="utf-8"), TEMPLATE)
