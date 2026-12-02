/*
 * IndexedDB wrapper (frozen contract, docs/MODULE-CONTRACT.md).
 * Database "notedawg", version 1.
 */
import { openDB } from "idb";
import type { IDBPDatabase } from "idb";

export const db: Promise<IDBPDatabase> = openDB("notedawg", 1, {
  upgrade(d) {
    d.createObjectStore("classes", { keyPath: "id" });
    d.createObjectStore("notes", { keyPath: "id" });
    d.createObjectStore("pages", { keyPath: "id" });
    d.createObjectStore("docs", { keyPath: "id" });
    /* out-of-line keys: value is the raw ArrayBuffer, key is the docId */
    d.createObjectStore("docblobs");
    /* out-of-line keys: recorder appends chunk metadata under the recId */
    d.createObjectStore("recchunks");
    d.createObjectStore("mutationQueue", { keyPath: "qid", autoIncrement: true });
    /* audio blobs whose upload exhausted retries; drained by RecordBar */
    d.createObjectStore("pendingUploads", { keyPath: "id" });
  },
});
