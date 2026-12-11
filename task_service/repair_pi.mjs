// Pi loads only this extension in the repair process. No default filesystem or shell tools.
import { createEditToolDefinition } from "@earendil-works/pi-coding-agent";
import { access, readFile, writeFile } from "node:fs/promises";
import { resolve } from "node:path";

export default function registerRepairEditor(pi) {
  const allowed = new Set(JSON.parse(process.env.REPAIR_PATHS).map(name => resolve(name)));
  async function checked(path) {
    if (!allowed.has(path)) {
      await writeFile(process.env.REPAIR_DENIED, "scope_violation");
      throw new Error("File outside the authorized repair scope");
    }
    return path;
  }
  const operations = {
    access: async path => access(await checked(path)),
    readFile: async path => readFile(await checked(path)),
    writeFile: async (path, content) => writeFile(await checked(path), content),
  };
  const edit = createEditToolDefinition(process.cwd(), { operations });
  pi.registerTool({ ...edit, name: "repair_edit" });
}
