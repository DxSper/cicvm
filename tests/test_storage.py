from cicvm import storage

BEFORE = """/mnt/HBpersistence:
total 6
drwxrwxrwx  3 root      0                36 Jan 01 00:00 .
drwxrwxrwx  3 root      0                36 Jan 01 00:00 Hmi
-rw-------  1 root      0                20 Jan 01 00:00 a b.CVA
-rw-------  1 root      0                 9 Jan 01 00:00 gone
lrwxrwxrwx  1 root      0                11 Jan 01  2009 link -> /mnt/x

/mnt/HBpersistence/Hmi:
total 0
"""


def test_changed_files():
    after = BEFORE.replace("20 Jan 01 00:00 a b", "20 Jan 01 00:07 a b").replace(" gone", " new") \
        .replace("36 Jan 01 00:00 Hmi", "72 Jan 01 00:07 Hmi")
    assert storage.compare(storage.parse(BEFORE), storage.parse(after)) == {
        "added": ["/mnt/HBpersistence/new"],
        "changed": ["/mnt/HBpersistence/a b.CVA"],
        "removed": ["/mnt/HBpersistence/gone"]}
    assert storage.parse(BEFORE)["/mnt/HBpersistence/link -> /mnt/x"].startswith("l")


def test_control_character_in_name_is_not_a_line_break():
    listing = BEFORE.replace("gone", "before\x85after").replace("\n", "\r\n")
    assert "/mnt/HBpersistence/before\x85after" in storage.parse(listing)


def test_eeprom_ranges():
    after = bytearray(256)
    after[3] = after[9] = after[100] = 1
    assert storage.ranges(bytes(256), bytes(after)) == [(3, 9), (100, 100)]
    assert storage.ranges(b"\1", b"\1\2") == [(1, 1)]
