import { startSDKServer } from "./server.js";

const socket = process.argv[2];
if (!socket) throw new Error("Provide the coordinator's private SDK socket");
const server = await startSDKServer(socket);
process.stdout.write("ready\n");
process.on("SIGTERM", () => {
  server.closeAllConnections();
  server.close();
  process.exit(0);
});
