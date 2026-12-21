// 本機 E2E 的 MongoDB：用 mongodb-memory-server 在指定 port 啟動，不用自己裝 MongoDB 或 Docker。CI 用 docker run 啟動，不跑這支。
// 啟動單一成員的 replica set：後端的階段與拖拉排序用交易（ADR 0008），單機模式不支援交易。
import { MongoMemoryReplSet } from 'mongodb-memory-server';

const port = Number(process.argv[2]);
const server = await MongoMemoryReplSet.create({
  replSet: { count: 1 },
  instanceOpts: [{ port, ip: '127.0.0.1' }],
});
console.log(`MongoDB 已啟動：${server.getUri()}`);

// e2eConfig.ts 的 gracefulShutdown 讓 Playwright 結束 webServer 時送 SIGTERM
for (const signal of ['SIGINT', 'SIGTERM']) {
  process.on(signal, async () => {
    await server.stop();
    console.log('MongoDB 已關閉');
    process.exit(0);
  });
}
