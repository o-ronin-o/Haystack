import os 
import struct 
import zlib
import threading 

MAGIC = b"HSY1"

_HDR_PREFIX = struct.Struct("!4sH")
_HDR_SUFFIX = struct.Struct("!QBI")


FLAG_LIVE = 0
FLAG_DELETED = 1


class HaystackStore:
    def __init__(self, volume_path: str):
        self.volume_path  = volume_path 
        self.index : dict[str, tuple[int, int, int,int]] = {}
        self._lock = threading.Lock()
        self._fh = open(volume_path,"a+b")
        self.rebuild_index()


    def write(self, photo_id: str, data: bytes) -> None:
        pid = photo_id.encode("utf-8")
        if len(pid) > 0xFFFF:
            raise ValueError("photo_id too long")
        crc = zlib.crc32(data) & 0xFFFFFFFF

        with self._lock:
            
            #seeking the end
            self._fh.seek(0, os.SEEK_END)
            

            prefix = _HDR_PREFIX.pack(MAGIC, len(pid))
            suffix = _HDR_SUFFIX.pack(len(data), FLAG_LIVE, crc)

            #writing in the end
            self._fh.write(prefix)
            self._fh.write(pid)
            self._fh.write(suffix)
            data_offset = self._fh.tell()

            self._fh.write(data)
            self._fh.flush()
            os.fsync(self._fh.fileno())

            self.index[photo_id] = (data_offset, len(data), FLAG_LIVE,crc)


    def read(self, photo_id: str) -> bytes | None:
        entry = self.index.get(photo_id)
        if entry is None: 
            return None
        offset, size, flags, expected_crc = entry
        if flags == FLAG_DELETED:
            return None
        
        with self._lock:
            self._fh.seek(offset)
            data = self._fh.read(size)

        if len(data) != size:
            raise IOError(f"short read for {photo_id} - data corruption")
        if (zlib.crc32(data) & 0xFFFFFFFF) != expected_crc:
            raise IOError(f"CRC mismatch for {photo_id} - data corruption")
        return data
        


    def delete(self, photo_id: str) -> bool:
        entry = self.index.get(photo_id)
        if entry is None: 
            return False
        offset, size, flags, crc = entry
        self.index[photo_id] = (offset, size, FLAG_DELETED,crc)

        with self._lock:
            self._fh.seek(0,os.SEEK_END)
            pid = photo_id.encode("utf-8")
            self._fh.write(_HDR_PREFIX.pack(MAGIC, len(pid)))
            self._fh.write(pid)
            self._fh.write(_HDR_SUFFIX.pack(0, FLAG_DELETED, 0))
            self._fh.flush()
            os.fsync(self._fh.fileno())

        return True

    def rebuild_index(self) -> None:
        self.index.clear()
        with self._lock:
            self._fh.seek(0)
            while True:
                prefix = self._fh.read(_HDR_PREFIX.size)
                if not prefix or len(prefix) < _HDR_PREFIX.size:
                    break  # end of file
                magic, id_len = _HDR_PREFIX.unpack(prefix)
                if magic != MAGIC:
                    raise IOError("bad magic at offset — file corrupt")
                pid_bytes = self._fh.read(id_len)
                suffix = self._fh.read(_HDR_SUFFIX.size)
                data_size, flags, crc = _HDR_SUFFIX.unpack(suffix)
                data_offset = self._fh.tell()
                # Skip over the data to reach the next needle.
                self._fh.seek(data_size, os.SEEK_CUR)
                try:
                    photo_id = pid_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                # Newest version wins; tombstone overrides older live entry.
                self.index[photo_id] = (data_offset, data_size, flags, crc)

    def close(self) -> None:
        self._fh.close()



if __name__ == "__main__":
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "vol0.hay")
        store = HaystackStore(path)

        # 1) Write two photos.
        store.write("photo-a", b"\x89PNG fake bytes AAAA")
        store.write("photo-b", b"\x89PNG fake bytes BB")
        assert store.read("photo-a") == b"\x89PNG fake bytes AAAA"
        assert store.read("photo-b") == b"\x89PNG fake bytes BB"

        # 2) Unknown id returns None.
        assert store.read("nope") is None

        # 3) Delete, then read returns None.
        assert store.delete("photo-a") is True
        assert store.read("photo-a") is None

        # 4) Restart: rebuild index from disk.
        store.close()
        store2 = HaystackStore(path)
        assert store2.read("photo-b") == b"\x89PNG fake bytes BB"
        assert store2.read("photo-a") is None       # tombstone survived
        assert store2.read("photo-b") is not None

        # 5) Overwrite same id: newest wins after rebuild.
        store2.write("photo-b", b"NEW VERSION")
        store2.close()
        store3 = HaystackStore(path)
        assert store3.read("photo-b") == b"NEW VERSION"
        store3.close()

        print("ALL STORE TESTS PASSED ✅")
        print(f"  volume size: {os.path.getsize(path)} bytes")
        print(f"  index entries: {len(store3.index)}")