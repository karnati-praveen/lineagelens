'use strict';
const fs = require('node:fs');
const os = require('node:os');
const { execFileSync } = require('node:child_process');
function lockFilePermissions(filePath) {
  if (process.platform === 'win32') {
    try {
      const user = process.env.USERNAME
        ? `${process.env.USERDOMAIN || os.hostname()}\\${process.env.USERNAME}`
        : os.userInfo().username;
      execFileSync('icacls', [filePath, '/inheritance:r', '/grant:r', `${user}:F`], {
        stdio: 'ignore',
      });
    } catch {
    }
  }
  try {fs.chmodSync(filePath, 0o600);} catch {}
}
module.exports = { lockFilePermissions };
