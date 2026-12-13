const test = require('node:test');
const assert = require('node:assert');
const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const { createService, mapQualitySlots, mapSongDetail, cleanLyric, QUALITY_WHITELIST } = require('../service');

function makeRequest(app, method, urlPath, headers = {}, body = null) {
  return new Promise((resolve, reject) => {
    const server = http.createServer(app);
    server.listen(0, '127.0.0.1', () => {
      const port = server.address().port;
      const req = http.request({
        host: '127.0.0.1',
        port,
        path: encodeURI(urlPath),
        method,
        headers: {
          ...headers,
          ...(body ? { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(body) } : {}),
        },
      }, (res) => {
        const chunks = [];
        res.on('data', chunk => chunks.push(chunk));
        res.on('end', () => {
          const rawBuffer = Buffer.concat(chunks);
          const text = rawBuffer.toString('utf-8');
          let json = null;
          try {
            json = JSON.parse(text);
          } catch {}
          server.close(() => {
            resolve({
              status: res.statusCode,
              headers: res.headers,
              body: json,
              text,
              buffer: rawBuffer,
            });
          });
        });
      });
      req.on('error', (err) => {
        server.close(() => reject(err));
      });
      if (body) req.write(body);
      req.end();
    });
  });
}

test('Node.js runtime version satisfies requirement >= 22.13.0', () => {
  const [major, minor] = process.versions.node.split('.').map(Number);
  assert.ok(major > 22 || (major === 22 && minor >= 13), `Current node version ${process.version} must be >= 22.13.0`);
});

test('Upstream SDK module exports all required functions', () => {
  const sdk = require('@neteasecloudmusicapienhanced/api');
  const requiredFns = [
    'cloudsearch', 'search', 'song_detail', 'song_url_v1', 'lyric_new', 'lyric',
    'artists', 'album', 'playlist_detail', 'playlist_catlist', 'playlist_highquality_tags',
    'login_status', 'login_qr_key', 'login_qr_create', 'login_qr_check', 'user_playlist',
    'recommend_songs', 'toplist', 'personalized', 'top_playlist', 'top_playlist_highquality',
    'recommend_resource',
  ];
  for (const fn of requiredFns) {
    assert.strictEqual(typeof sdk[fn], 'function', `SDK must export ${fn}`);
  }
});

test('Quality slots and lyric cleaning functions', () => {
  const rawSong = {
    id: 101,
    name: 'Song A',
    ar: [{ name: 'Artist A' }],
    al: { name: 'Album A', picUrl: 'http://pic.jpg' },
    dt: 240000,
    fee: 1,
    l: { size: 1000, br: 128000 },
    h: { size: 2000, br: 320000 },
    sq: { size: 5000, br: 999000 },
  };
  const mapped = mapSongDetail(rawSong, { maxbr: 999000 });
  assert.strictEqual(mapped.song_id, 101);
  assert.strictEqual(mapped.name, 'Song A');
  assert.strictEqual(mapped.artist, 'Artist A');
  assert.strictEqual(mapped.album_name, 'Album A');
  assert.deepStrictEqual(mapped.artists, [{ id: 0, name: 'Artist A' }]);
  assert.strictEqual(mapped.artist_id, 0);
  assert.strictEqual(mapped.album_id, 0);
  assert.strictEqual(mapped.duration_ms, 240000);
  assert.strictEqual(mapped.maxbr, 999000);
  assert.strictEqual(mapped.has_sq, true);
  assert.strictEqual(mapped.has_hr, false);
  assert.strictEqual(mapped.qualities.standard.file_size, 1000);
  assert.strictEqual(mapped.qualities.exhigh.file_size, 2000);
  assert.strictEqual(mapped.qualities.lossless.file_size, 5000);
  assert.strictEqual(mapped.qualities.hires, undefined);

  const rawLrc = '{"t":0,"c":[{"tx":"作词: "}]}\n[00:10.00]Line 1\n{"t":2000,"c":[{"tx":"作曲: "}]}\n[00:20.00]Line 2';
  const cleaned = cleanLyric(rawLrc);
  assert.strictEqual(cleaned, '[00:10.00]Line 1\n[00:20.00]Line 2');
});

test('GET /api/v1 artist search and detail contracts expose native IDs', async () => {
  const mockSdk = {
    cloudsearch: async ({ keywords, type }) => {
      assert.strictEqual(keywords, '周杰伦');
      assert.strictEqual(type, 100);
      return { body: { result: { artists: [{
        id: 6458, name: '周杰伦', picUrl: 'http://pic/artist.jpg',
        alias: ['Jay'], albumSize: 20, musicSize: 300,
      }] } } };
    },
    artist_songs: async ({ id, limit, offset, order }) => {
      assert.strictEqual(id, 6458);
      assert.strictEqual(limit, 20);
      assert.strictEqual(offset, 0);
      assert.strictEqual(order, 'hot');
      return { body: { total: 1, songs: [{
        id: 186016, name: '晴天', ar: [{ id: 6458, name: '周杰伦' }],
        al: { id: 3920, name: '叶惠美', picUrl: 'http://pic/album.jpg' }, dt: 269000,
      }], privileges: [] } };
    },
    artist_album: async ({ id, limit, offset }) => {
      assert.strictEqual(id, 6458);
      assert.strictEqual(limit, 20);
      assert.strictEqual(offset, 0);
      return { body: { artist: { albumSize: 1 }, hotAlbums: [{
        id: 3920, name: '叶惠美', picUrl: 'http://pic/album.jpg',
        artists: [{ id: 6458, name: '周杰伦' }], size: 10, publishTime: 1000,
      }] } };
    },
  };
  const service = createService({ sdk: mockSdk });

  const search = await makeRequest(service.app, 'GET', '/api/v1/search?keyword=周杰伦&type=artist');
  assert.strictEqual(search.body.data[0].id, 6458);
  assert.strictEqual(search.body.data[0].musicSize, 300);

  const tracks = await makeRequest(
    service.app, 'GET', '/api/v1/artist/6458/tracks?limit=20&offset=0&order=hot');
  assert.strictEqual(tracks.body.total, 1);
  assert.strictEqual(tracks.body.data[0].artist_id, 6458);
  assert.strictEqual(tracks.body.data[0].album_id, 3920);
  assert.deepStrictEqual(tracks.body.data[0].artists, [{ id: 6458, name: '周杰伦' }]);

  const albums = await makeRequest(
    service.app, 'GET', '/api/v1/artist/6458/albums?limit=20&offset=0');
  assert.strictEqual(albums.body.total, 1);
  assert.strictEqual(albums.body.data[0].id, 3920);
  assert.strictEqual(albums.body.data[0].artistName, '周杰伦');
  assert.deepStrictEqual(albums.body.data[0].artists, [{ id: 6458, name: '周杰伦' }]);
});

test('GET /healthz returns netease provider and upstream version offline', async () => {
  const mockSdk = {};
  const service = createService({ sdk: mockSdk });
  const res = await makeRequest(service.app, 'GET', '/healthz');
  assert.strictEqual(res.status, 200);
  assert.strictEqual(res.body.status, 'ok');
  assert.strictEqual(res.body.provider, 'netease');
  assert.strictEqual(res.body.upstream, '@neteasecloudmusicapienhanced/api');
  assert.strictEqual(res.body.version, '4.41.1');
});

test('artist catalogs distinguish missing counts and real zero without using page length', async () => {
  const service = createService({ sdk: {
    cloudsearch: async () => ({ body: { result: { artists: [
      { id: 1, name: 'Unknown' }, { id: 2, name: 'Empty', musicSize: 0 },
    ] } } }),
    artist_songs: async ({ id }) => ({ body: id === 1
      ? { songs: [{ id: 300, name: 'One page row' }] }
      : { songs: [], total: 0 } }),
  } });
  const search = await makeRequest(service.app, 'GET', '/api/v1/search?keyword=artist&type=artist');
  assert.deepStrictEqual(search.body.data.map(row => row.musicSize), [null, 0]);
  const unknown = await makeRequest(service.app, 'GET', '/api/v1/artist/1/tracks?limit=1');
  assert.strictEqual(unknown.body.total, null);
  assert.strictEqual(unknown.body.data.length, 1);
  const empty = await makeRequest(service.app, 'GET', '/api/v1/artist/2/tracks?limit=1');
  assert.strictEqual(empty.body.total, 0);
});

test('GET /api/v1/search validation and mapping', async () => {
  const mockSdk = {
    cloudsearch: async ({ keywords, type, limit, offset }) => {
      assert.strictEqual(keywords, 'Beyond');
      assert.strictEqual(type, 1);
      return {
        body: {
          result: {
            songs: [
              { id: 101, name: '海阔天空', ar: [{ name: 'Beyond' }], al: { name: '海阔天空' }, dt: 320000, fee: 0 },
              { id: 102, name: '光辉岁月', ar: [{ name: 'Beyond' }], al: { name: '光辉岁月' }, dt: 300000, fee: 1 },
            ],
          },
        },
      };
    },
    song_url_v1: async ({ id }) => {
      assert.strictEqual(id, '101,102');
      return {
        body: {
          data: [
            { id: 101, url: 'http://cdn/101.mp3', code: 200, fee: 0 },
            { id: 102, url: '', code: 404, fee: 1 }, // unplayable
          ],
        },
      };
    },
    login_status: async () => ({ body: { data: { profile: null } } }),
  };

  const service = createService({ sdk: mockSdk });
  // Empty keyword
  const emptyRes = await makeRequest(service.app, 'GET', '/api/v1/search?keyword=');
  assert.strictEqual(emptyRes.status, 400);

  // Invalid type
  const invalidTypeRes = await makeRequest(service.app, 'GET', '/api/v1/search?keyword=test&type=invalid');
  assert.strictEqual(invalidTypeRes.status, 400);

  // Valid song search: 102 filtered out as unplayable
  const songRes = await makeRequest(service.app, 'GET', '/api/v1/search?keyword=Beyond&type=song');
  assert.strictEqual(songRes.status, 200);
  assert.strictEqual(songRes.body.ok, true);
  assert.strictEqual(songRes.body.data.length, 1);
  assert.strictEqual(songRes.body.data[0].song_id, 101);
  assert.strictEqual(songRes.body.data[0].artist, 'Beyond');
});

test('GET /api/v1/songs/detail batches and preserves requested order', async () => {
  const mockSdk = {
    song_detail: async ({ ids }) => {
      const idList = ids.split(',').map(Number);
      return {
        body: {
          songs: idList.map(id => ({
            id,
            name: `Song ${id}`,
            ar: [{ name: `Artist ${id}` }],
            al: { name: `Album ${id}`, picUrl: `http://pic/${id}.jpg` },
            dt: id * 1000,
            sq: { size: 10000, br: 999000 },
          })),
          privileges: idList.map(id => ({ id, maxbr: 999000 })),
        },
      };
    },
  };

  const service = createService({ sdk: mockSdk });
  const res = await makeRequest(service.app, 'GET', '/api/v1/songs/detail?ids=50,10,30');
  assert.strictEqual(res.status, 200);
  assert.strictEqual(res.body.ok, true);
  assert.deepStrictEqual(res.body.data.map(x => x.song_id), [50, 10, 30]);
  assert.strictEqual(res.body.data[0].album_pic_url, 'http://pic/50.jpg');
  assert.strictEqual(res.body.data[0].has_sq, true);
  assert.strictEqual(res.body.data[0].maxbr, 999000);

  // Validation errors
  const emptyParam = await makeRequest(service.app, 'GET', '/api/v1/songs/detail');
  assert.strictEqual(emptyParam.status, 422);
  const invalidId = await makeRequest(service.app, 'GET', '/api/v1/songs/detail?ids=10,abc');
  assert.strictEqual(invalidId.status, 422);
});

test('GET /api/v1/song/:song_id/url caching and quality validation', async () => {
  let callCount = 0;
  const mockSdk = {
    song_url_v1: async ({ id, level }) => {
      callCount += 1;
      return {
        body: {
          data: [
            { id, url: `http://cdn/${id}-${level}.flac`, code: 200, expi: 3600, level },
          ],
        },
      };
    },
  };

  const service = createService({ sdk: mockSdk });
  // Invalid quality
  const badQuality = await makeRequest(service.app, 'GET', '/api/v1/song/123/url?quality=ultra');
  assert.strictEqual(badQuality.status, 400);

  // First call (resolves and caches)
  const res1 = await makeRequest(service.app, 'GET', '/api/v1/song/123/url?quality=lossless');
  assert.strictEqual(res1.status, 200);
  assert.strictEqual(res1.body.data.code, 200);
  assert.strictEqual(res1.body.data.expiry_source, 'policy');
  assert.strictEqual(callCount, 1);

  // Second call (cache hit)
  const res2 = await makeRequest(service.app, 'GET', '/api/v1/song/123/url?quality=lossless');
  assert.strictEqual(res2.status, 200);
  assert.strictEqual(callCount, 1);

  // Fresh call (bypasses cache read)
  const resFresh = await makeRequest(service.app, 'GET', '/api/v1/song/123/url?quality=lossless&fresh=1');
  assert.strictEqual(resFresh.status, 200);
  assert.strictEqual(callCount, 2);
});

test('playback failures are handled, not cached, and do not terminate the service', async () => {
  let callCount = 0;
  const service = createService({
    sdk: {
      song_url_v1: async ({ id }) => {
        callCount += 1;
        if (callCount === 1) throw new Error('upstream offline');
        if (callCount === 2) return { body: { code: 500 } };
        return { body: { code: 200, data: [{ id, code: 200, url: 'https://cdn.test/song.flac' }] } };
      },
    },
  });

  const failed = await makeRequest(service.app, 'GET', '/api/v1/song/123/url');
  assert.strictEqual(failed.status, 502);
  await new Promise(resolve => setImmediate(resolve));
  const malformed = await makeRequest(service.app, 'GET', '/api/v1/song/123/url');
  assert.strictEqual(malformed.status, 502);
  await new Promise(resolve => setImmediate(resolve));
  const retry = await makeRequest(service.app, 'GET', '/api/v1/song/123/url');
  assert.strictEqual(retry.status, 200);
  assert.strictEqual(retry.body.data.url, 'https://cdn.test/song.flac');
  assert.strictEqual(callCount, 3);
});

test('batch playback probe follows the installed SDK query contract', async () => {
  const upstream = require('@neteasecloudmusicapienhanced/api/module/song_url_v1');
  let sentIds;
  const service = createService({
    sdk: {
      song_url_v1: query => upstream(query, async (url, data) => {
        sentIds = data.ids;
        return { body: { data: [{ id: 101, code: 200, url: 'https://cdn.test/101.mp3', fee: 0 }] } };
      }),
      login_status: async () => ({ body: { data: { profile: null } } }),
    },
  });
  const playable = await service.filterPlayableSongIds([101, 102]);
  assert.strictEqual(sentIds, '[101,102]');
  assert.deepStrictEqual([...playable], [101]);
});

test('GET /api/v1/song/:song_id/lyric extracts lyric and tlyric filtering JSON metadata', async () => {
  const mockSdk = {
    lyric_new: async ({ id }) => {
      return {
        body: {
          lrc: { lyric: '{"t":0,"c":[{"tx":"作词"}]}\n[00:01.00]First lyric\n[00:05.00]Second lyric' },
          tlyric: { lyric: '[00:01.00]第一句歌词\n[00:05.00]第二句歌词' },
        },
      };
    },
  };

  const service = createService({ sdk: mockSdk });
  const res = await makeRequest(service.app, 'GET', '/api/v1/song/888/lyric');
  assert.strictEqual(res.status, 200);
  assert.strictEqual(res.body.ok, true);
  assert.strictEqual(res.body.data.lyric, '[00:01.00]First lyric\n[00:05.00]Second lyric');
  assert.strictEqual(res.body.data.tlyric, '[00:01.00]第一句歌词\n[00:05.00]第二句歌词');
});

test('GET /api/v1/public-playlists/capabilities and categories', async () => {
  const mockSdk = {
    login_status: async () => ({ body: { data: { profile: null } } }),
    playlist_catlist: async () => ({
      body: {
        categories: { '0': '语种', '1': '风格' },
        sub: [
          { name: '华语', category: 0 },
          { name: '欧美', category: 0 },
          { name: '流行', category: 1 },
        ],
      },
    }),
    playlist_highquality_tags: async () => ({
      body: { tags: [{ name: '华语' }, { name: '摇滚' }] },
    }),
  };

  const service = createService({ sdk: mockSdk });
  const capsRes = await makeRequest(service.app, 'GET', '/api/v1/public-playlists/capabilities');
  assert.strictEqual(capsRes.status, 200);
  assert.strictEqual(capsRes.body.ok, true);
  assert.strictEqual(capsRes.body.provider, 'netease');
  assert.strictEqual(capsRes.body.sources[0].channels.length, 6);

  const catRes = await makeRequest(service.app, 'GET', '/api/v1/public-playlists/categories');
  assert.strictEqual(catRes.status, 200);
  assert.strictEqual(catRes.body.ok, true);
  assert.ok(catRes.body.tags['语种']);
  assert.strictEqual(catRes.body.highquality_tags.length, 2);
});

test('Auth workflow: QR creation, status, and check 803 cookie persistence', async (t) => {
  const tempDir = path.join('/tmp', `fn-test-session-${Date.now()}`);
  const sessionFile = path.join(tempDir, 'session.json');

  let savedUnikey = 'test-unikey-12345';
  const mockSdk = {
    login_status: async ({ cookie }) => {
      if (cookie && cookie.includes('MUSIC_U=valid_test_token')) {
        return { body: { data: { profile: { userId: 99999, nickname: 'Tester', vipType: 1 } } } };
      }
      return { body: { data: { profile: null } } };
    },
    login_qr_key: async () => ({ body: { data: { unikey: savedUnikey } } }),
    login_qr_create: async ({ key }) => ({ body: { data: { qrurl: `https://music.163.com/login?codekey=${key}`, qrimg: 'data:image/png;base64,...' } } }),
    login_qr_check: async ({ key }) => ({
      body: { code: 803, cookie: 'MUSIC_U=valid_test_token; __csrf=test_csrf' },
      cookie: ['MUSIC_U=valid_test_token; Path=/', '__csrf=test_csrf; Path=/'],
    }),
  };

  const service = createService({ sdk: mockSdk, sessionFile });

  // Check status before login (anonymous)
  const statusBefore = await makeRequest(service.app, 'GET', '/api/v1/auth/status');
  assert.strictEqual(statusBefore.status, 200);
  assert.strictEqual(statusBefore.body.data.logged_in, false);
  assert.strictEqual(statusBefore.body.data.user_id, 0);

  // Initiate login QR
  const loginRes = await makeRequest(service.app, 'POST', '/api/v1/auth/login');
  assert.strictEqual(loginRes.status, 200);
  assert.strictEqual(loginRes.body.data.unikey, savedUnikey);
  assert.ok(loginRes.body.data.qr_ascii.length > 0);

  // Check QR image endpoint
  const qrPng = await makeRequest(service.app, 'GET', '/api/v1/auth/login/qr.png');
  assert.strictEqual(qrPng.status, 200);
  assert.strictEqual(qrPng.headers['content-type'], 'image/png');
  assert.strictEqual(qrPng.buffer.slice(0, 4).toString('hex'), '89504e47');

  // QR poll 803 (authorized)
  const checkRes = await makeRequest(service.app, 'GET', `/api/v1/auth/login/check?unikey=${savedUnikey}`);
  assert.strictEqual(checkRes.status, 200);
  assert.strictEqual(checkRes.body.data.code, 803);

  // Verify session file persisted on disk with 0600 mode
  assert.ok(fs.existsSync(sessionFile), 'Session file must exist');
  const diskSession = JSON.parse(fs.readFileSync(sessionFile, 'utf-8'));
  assert.strictEqual(diskSession.version, 1);
  assert.ok(diskSession.cookie_str.includes('MUSIC_U=valid_test_token'));

  // Check status after login (should be logged in)
  const statusAfter = await makeRequest(service.app, 'GET', '/api/v1/auth/status');
  assert.strictEqual(statusAfter.status, 200);
  assert.strictEqual(statusAfter.body.data.logged_in, true);
  assert.strictEqual(statusAfter.body.data.user_id, 99999);
});

test('persisted device identity is reused and stale login probes cannot replace a new session', async () => {
  let resolveOldStatus;
  const seenCookies = [];
  const service = createService({
    sdk: {
      login_status: async ({ cookie }) => {
        seenCookies.push(cookie);
        if (seenCookies.length === 1) {
          return new Promise(resolve => { resolveOldStatus = resolve; });
        }
        return { body: { data: { profile: { userId: 2, nickname: 'new' } } } };
      },
    },
    sessionFile: path.join('/tmp', `fn-test-device-${process.pid}-${Date.now()}`, 'session.json'),
  });
  service.saveSession({ cookie_str: 'MUSIC_U=old', device_id: 'device-old' });
  const oldProbe = service.checkLoginStatus(true);
  service.saveSession({ cookie_str: 'MUSIC_U=new', device_id: 'device-new' });
  service.resetCaches();
  resolveOldStatus({ body: { data: { profile: { userId: 1, nickname: 'old' } } } });
  const result = await oldProbe;
  assert.strictEqual(result.user_id, 2);
  assert.match(seenCookies[0], /deviceId=device-old/);
  assert.match(seenCookies[1], /deviceId=device-new/);
  assert.strictEqual((await service.checkLoginStatus()).user_id, 2);
});

test('Artist, Album, Playlist, and Toplist endpoints', async () => {
  const mockSdk = {
    artists: async ({ id, limit }) => ({
      body: {
        artist: { id, name: 'Artist Name' },
        hotSongs: [{ id: 1, name: 'Song 1' }, { id: 2, name: 'Song 2' }],
      },
    }),
    album: async ({ id }) => ({
      body: {
        album: { id, name: 'Album Name' },
        songs: [{ id: 10, name: 'Song 10' }],
      },
    }),
    playlist_detail: async ({ id }) => ({
      body: {
        playlist: {
          id,
          name: 'Playlist Name',
          trackIds: [{ id: 100 }, { id: 200 }],
          trackCount: 2,
        },
      },
    }),
    toplist: async () => ({
      body: {
        list: [{ id: 3778678, name: '热歌榜' }],
      },
    }),
    song_detail: async ({ ids }) => ({
      body: {
        songs: ids.split(',').map(id => ({ id: Number(id), name: `Song ${id}`, fee: 0, dt: 180000 })),
        privileges: ids.split(',').map(id => ({ id: Number(id), maxbr: 999000 })),
      },
    }),
    song_url_v1: async ({ id }) => ({
      body: {
        data: id.split(',').map(value => ({ id: Number(value), url: `http://audio/${value}.mp3`, code: 200, fee: 0 })),
      },
    }),
    login_status: async () => ({ body: { data: { profile: null } } }),
  };

  const service = createService({ sdk: mockSdk });

  // Artist
  const artistRes = await makeRequest(service.app, 'GET', '/api/v1/artist/123?limit=10');
  assert.strictEqual(artistRes.status, 200);
  assert.strictEqual(artistRes.body.artist.id, 123);
  assert.strictEqual(artistRes.body.hotSongs.length, 2);

  // Album
  const albumRes = await makeRequest(service.app, 'GET', '/api/v1/album/456');
  assert.strictEqual(albumRes.status, 200);
  assert.strictEqual(albumRes.body.album.id, 456);
  assert.strictEqual(albumRes.body.songs.length, 1);

  // Playlist
  const plRes = await makeRequest(service.app, 'GET', '/api/v1/playlist/789');
  assert.strictEqual(plRes.status, 200);
  assert.strictEqual(plRes.body.playlist.id, 789);

  // Toplist list
  const tlRes = await makeRequest(service.app, 'GET', '/api/v1/toplist');
  assert.strictEqual(tlRes.status, 200);
  assert.strictEqual(tlRes.body.data.length, 1);

  // Toplist index 0
  const tlIndexRes = await makeRequest(service.app, 'GET', '/api/v1/toplist?index=0');
  assert.strictEqual(tlIndexRes.status, 200);
  assert.strictEqual(tlIndexRes.body.index, 0);
  assert.strictEqual(tlIndexRes.body.data.length, 2);
});

test('User playlists, recommend songs, and public playlist tracks', async () => {
  const mockSdk = {
    login_status: async () => ({
      body: { data: { profile: { userId: 12345, nickname: 'TestUser', vipType: 0 } } },
    }),
    user_playlist: async ({ uid }) => ({
      body: {
        playlist: [
          { id: 901, name: 'My Playlist 1', trackCount: 15, userId: uid, createTime: 1700000000000 },
        ],
      },
    }),
    playlist_detail: async ({ id }) => ({
      body: {
        playlist: {
          id,
          name: 'Pl Name',
          trackIds: [{ id: 501 }, { id: 502 }],
          trackCount: 2,
        },
      },
    }),
    recommend_songs: async () => ({
      body: {
        data: {
          dailySongs: [{ id: 501, name: 'Daily 1', fee: 1 }, { id: 502, name: 'Daily 2', fee: 0 }],
        },
      },
    }),
    song_detail: async ({ ids }) => ({
      body: {
        songs: ids.split(',').map(id => ({
          id: Number(id),
          name: `Track ${id}`,
          fee: Number(id) === 501 ? 1 : 0, // 501 is VIP
          dt: 200000,
        })),
        privileges: ids.split(',').map(id => ({ id: Number(id), maxbr: 320000 })),
      },
    }),
    song_url_v1: async ({ id }) => ({
      body: {
        data: id.split(',').map(value => ({ id: Number(value), url: `http://audio/${value}.mp3`, code: 200, fee: Number(value) === 501 ? 1 : 0 })),
      },
    }),
  };

  const service = createService({ sdk: mockSdk });

  // User playlists
  const upRes = await makeRequest(service.app, 'GET', '/api/v1/user/playlists');
  assert.strictEqual(upRes.status, 200);
  assert.strictEqual(upRes.body.ok, true);
  assert.strictEqual(upRes.body.logged_in, true);
  assert.strictEqual(upRes.body.account_uid, 12345);
  assert.strictEqual(upRes.body.data[0].playlist_id, 901);

  // User playlist tracks (fee=1 has needs_vip=true when vipType=0)
  const uptRes = await makeRequest(service.app, 'GET', '/api/v1/user/playlists/901/tracks');
  assert.strictEqual(uptRes.status, 200);
  assert.strictEqual(uptRes.body.ok, true);
  const track501 = uptRes.body.data.find(t => t.song_id === 501);
  const track502 = uptRes.body.data.find(t => t.song_id === 502);
  assert.strictEqual(track501.needs_vip, true);
  assert.strictEqual(track502.needs_vip, undefined);

  // Paging metadata (issue #133): total is the full trackIds length, offset slices
  const page1 = await makeRequest(service.app, 'GET', '/api/v1/user/playlists/901/tracks?offset=0&limit=1');
  assert.strictEqual(page1.status, 200);
  assert.strictEqual(page1.body.ok, true);
  assert.strictEqual(page1.body.total, 2);
  assert.strictEqual(page1.body.offset, 0);
  assert.strictEqual(page1.body.data.length, 1);
  assert.strictEqual(page1.body.data[0].song_id, 501);
  const page2 = await makeRequest(service.app, 'GET', '/api/v1/user/playlists/901/tracks?offset=1&limit=1');
  assert.strictEqual(page2.body.data.length, 1);
  assert.strictEqual(page2.body.data[0].song_id, 502);
  const beyond = await makeRequest(service.app, 'GET', '/api/v1/user/playlists/901/tracks?offset=5&limit=100');
  assert.strictEqual(beyond.body.data.length, 0);
  assert.strictEqual(beyond.body.total, 2);

  // Recommend songs
  const recRes = await makeRequest(service.app, 'GET', '/api/v1/recommend/songs');
  assert.strictEqual(recRes.status, 200);
  assert.strictEqual(recRes.body.ok, true);
  assert.strictEqual(recRes.body.data.length, 2);

  // Public playlist tracks
  const pptRes = await makeRequest(service.app, 'GET', '/api/v1/public-playlists/901/tracks');
  assert.strictEqual(pptRes.status, 200);
  assert.strictEqual(pptRes.body.ok, true);
  assert.strictEqual(pptRes.body.total, 2);
  assert.strictEqual(pptRes.body.truncated, false);
});

test('QR image and text aliases match original endpoints', async () => {
  const mockSdk = {
    login_qr_key: async () => ({ body: { data: { unikey: 'alias-test-key' } } }),
  };
  const service = createService({ sdk: mockSdk });

  const qr1 = await makeRequest(service.app, 'GET', '/api/v1/auth/login/qr.png');
  const qr2 = await makeRequest(service.app, 'GET', '/api/v1/auth/qr.png');
  assert.strictEqual(qr1.status, 200);
  assert.strictEqual(qr2.status, 200);
  assert.strictEqual(qr1.headers['content-type'], 'image/png');
  assert.strictEqual(qr2.headers['content-type'], 'image/png');
  assert.deepStrictEqual(qr1.buffer, qr2.buffer);

  const txt1 = await makeRequest(service.app, 'GET', '/api/v1/auth/login/qr');
  const txt2 = await makeRequest(service.app, 'GET', '/api/v1/auth/qr');
  assert.strictEqual(txt1.status, 200);
  assert.strictEqual(txt2.status, 200);
  assert.strictEqual(txt1.text, txt2.text);
  assert.ok(txt1.text.endsWith('\n'));
});

test('public playlist search forwards remaining timeout to cloudsearch', async () => {
  let seen = null;
  const mockSdk = {
    cloudsearch: async (params) => {
      seen = params;
      return { body: { result: { playlists: [], playlistCount: 0 } } };
    },
  };
  const service = createService({ sdk: mockSdk, timeoutMs: 10000 });
  const res = await makeRequest(
    service.app,
    'GET',
    '/api/v1/public-playlists?source=netease&channel=search&keyword=abc&timeout_ms=250',
  );
  assert.strictEqual(res.status, 200);
  assert.strictEqual(res.body.ok, true);
  assert.strictEqual(seen.type, 1000);
  assert.strictEqual(seen.timeout, 250);
  assert.strictEqual(seen.keywords, 'abc');
});

test('public playlist tracks reuse embedded playlist_detail tracks and only fetch missing IDs', async () => {
  let songDetailCalls = [];
  const mockSdk = {
    login_status: async () => ({ body: { data: { profile: null } } }),
    playlist_detail: async () => ({
      body: {
        playlist: {
          id: 2124964378,
          name: '张敬轩',
          trackCount: 3,
          trackIds: [{ id: 101 }, { id: 102 }, { id: 103 }],
          tracks: [
            { id: 101, name: '酷爱', ar: [{ name: '张敬轩' }], al: { name: '酷爱', picUrl: 'http://p/101.jpg' }, dt: 210000, fee: 0 },
            { id: 102, name: '春秋', ar: [{ name: '张敬轩' }], al: { name: 'No. Eleven', picUrl: 'http://p/102.jpg' }, dt: 240000, fee: 1 },
          ],
        },
        privileges: [
          { id: 101, maxbr: 999000 },
          { id: 102, maxbr: 320000 },
        ],
      },
    }),
    song_detail: async ({ ids }) => {
      songDetailCalls.push(ids);
      return {
        body: {
          songs: [{ id: 103, name: '樱花树下', ar: [{ name: '张敬轩' }], al: { name: 'Urban Emotions' }, dt: 250000, fee: 0 }],
          privileges: [{ id: 103, maxbr: 999000 }],
        },
      };
    },
  };

  const service = createService({ sdk: mockSdk, retryDelayMs: 5 });
  const res = await makeRequest(service.app, 'GET', '/api/v1/public-playlists/2124964378/tracks');
  assert.strictEqual(res.status, 200);
  assert.strictEqual(res.body.ok, true);
  assert.deepStrictEqual(res.body.data.map(x => x.song_id), [101, 102, 103]);
  assert.strictEqual(res.body.data[0].maxbr, 999000);
  assert.strictEqual(res.body.data[1].needs_vip, true);
  assert.deepStrictEqual(songDetailCalls, ['103']);
});

test('public playlist tracks retry transient -448 and map persistent -448 to 503', async () => {
  let attempt = 0;
  const retryingService = createService({
    retryDelayMs: 5,
    sdk: {
      login_status: async () => ({ body: { data: { profile: null } } }),
      playlist_detail: async () => {
        attempt += 1;
        if (attempt === 1) {
          throw { status: 400, body: { code: -448, msg: '服务器忙碌，请稍后再试！' } };
        }
        return {
          body: {
            playlist: {
              id: 2124964378,
              trackCount: 1,
              trackIds: [{ id: 101 }],
              tracks: [{ id: 101, name: '酷爱', ar: [{ name: '张敬轩' }], al: { name: '酷爱' }, dt: 210000, fee: 0 }],
            },
          },
        };
      },
    },
  });

  const okRes = await makeRequest(retryingService.app, 'GET', '/api/v1/public-playlists/2124964378/tracks');
  assert.strictEqual(okRes.status, 200);
  assert.strictEqual(okRes.body.data.length, 1);
  assert.strictEqual(attempt, 2);

  const failingService = createService({
    retryDelayMs: 5,
    sdk: {
      playlist_detail: async () => {
        throw { status: 400, body: { code: -448, msg: '服务器忙碌，请稍后再试！' } };
      },
    },
  });
  const failRes = await makeRequest(failingService.app, 'GET', '/api/v1/public-playlists/2124964378/tracks');
  assert.strictEqual(failRes.status, 503);
  assert.strictEqual(failRes.body.upstream_code, -448);
  assert.match(failRes.body.detail, /服务器忙碌/);
});

test('GET /api/v1/search?mode=manual_save exposes quality/entitlement metadata without playable filtering', async () => {
  const mockSdk = {
    login_status: async () => ({ body: { data: { profile: { userId: 42, vipType: 0 } } } }),
    cloudsearch: async () => ({
      body: {
        result: {
          songs: [
            {
              id: 201,
              name: 'Sky Song',
              ar: [{ name: 'Artist 1' }],
              al: { name: 'Album 1' },
              dt: 200000,
              fee: 1,
              sq: { size: 3000, br: 999000 },
              privilege: { maxBrLevel: 'jymaster', plLevel: 'sky', maxbr: 1999000, fee: 1, st: 0 },
            },
            {
              id: 202,
              name: 'Copyright Song',
              ar: [{ name: 'Artist 2' }],
              al: { name: 'Album 2' },
              dt: 180000,
              fee: 0,
              privilege: { st: -1, maxBrLevel: 'exhigh', maxbr: 320000 },
            },
          ],
        },
      },
    }),
    song_url_v1: async () => {
      throw new Error('manual_save search must not invoke filterPlayableSongIds');
    },
  };
  const service = createService({ sdk: mockSdk });
  const res = await makeRequest(service.app, 'GET', '/api/v1/search?keyword=test&type=song&mode=manual_save');
  assert.strictEqual(res.status, 200);
  assert.strictEqual(res.body.mode, 'manual_save');
  assert.strictEqual(res.body.data.length, 2);

  assert.strictEqual(res.body.data[0].song_id, 201);
  assert.strictEqual(res.body.data[0].has_sq, true);
  assert.strictEqual(res.body.data[0].has_hr, true);
  assert.strictEqual(res.body.data[0].has_jm, true);
  assert.strictEqual(res.body.data[0].has_sky, true);
  assert.strictEqual(res.body.data[0].max_quality, 'sky');
  assert.strictEqual(res.body.data[0].playable_status, 'vip_required');

  assert.strictEqual(res.body.data[1].song_id, 202);
  assert.strictEqual(res.body.data[1].max_quality, 'exhigh');
  assert.strictEqual(res.body.data[1].playable_status, 'copyright');
});

test('GET /api/v1/user/playlists/:id/member-snapshot enforces switch, auth, consistency, and complete manifest', async () => {
  const disabledService = createService({ sdk: {}, snapshotEnabled: false });
  const disabledRes = await makeRequest(disabledService.app, 'GET', '/api/v1/user/playlists/123/member-snapshot');
  assert.strictEqual(disabledRes.status, 503);
  assert.strictEqual(disabledRes.body.ok, false);
  assert.strictEqual(disabledRes.body.error, 'manifest_disabled');

  const loggedOutService = createService({
    snapshotEnabled: true,
    sdk: {
      user_account: async () => ({ body: { code: 301 } }),
    },
  });
  const loggedOutRes = await makeRequest(loggedOutService.app, 'GET', '/api/v1/user/playlists/123/member-snapshot');
  assert.strictEqual(loggedOutRes.status, 200);
  assert.strictEqual(loggedOutRes.body.ok, true);
  assert.strictEqual(loggedOutRes.body.status, 'not_logged_in');
  assert.strictEqual(loggedOutRes.body.error_code, 'NOT_LOGGED_IN');

  const stableService = createService({
    snapshotEnabled: true,
    sdk: {
      user_account: async () => ({ body: { code: 200, account: { id: 888 }, profile: { userId: 888 } } }),
      playlist_detail: async ({ id, n, s }) => {
        assert.strictEqual(id, 3234567890123);
        assert.strictEqual(n, 1001);
        assert.strictEqual(s, 0);
        return {
          body: {
            code: 200,
            playlist: {
              id: 3234567890123,
              trackCount: 2,
              updateTime: 1700000000000,
              trackIds: [{ id: 10 }, { id: 20 }],
            },
          },
        };
      },
    },
  });
  const okRes = await makeRequest(stableService.app, 'GET', '/api/v1/user/playlists/3234567890123/member-snapshot');
  assert.strictEqual(okRes.status, 200);
  assert.strictEqual(okRes.body.ok, true);
  assert.strictEqual(okRes.body.status, 'complete');
  assert.strictEqual(okRes.body.error_code, null);
  assert.strictEqual(okRes.body.enumeration_complete, true);
  assert.strictEqual(okRes.body.account_uid, 888);
  assert.strictEqual(okRes.body.position_count, 2);
  assert.match(okRes.body.source_fingerprint, /^[0-9a-f]{64}$/);
  assert.strictEqual(okRes.body.source_artifact.package, 'fnmusic-netease');
  assert.strictEqual(okRes.body.source_artifact.dist_info_present, true);
  assert.deepStrictEqual(okRes.body.positions, [
    { position: 1, track_id: 10, error_code: null },
    { position: 2, track_id: 20, error_code: null },
  ]);

  let callCount = 0;
  const driftService = createService({
    snapshotEnabled: true,
    sdk: {
      user_account: async () => ({ body: { code: 200, account: { id: 888 } } }),
      playlist_detail: async () => {
        callCount += 1;
        return {
          body: {
            code: 200,
            playlist: {
              id: 123,
              trackCount: 2,
              updateTime: 1700000000000,
              trackIds: callCount === 1 ? [{ id: 10 }, { id: 20 }] : [{ id: 10 }, { id: 30 }],
            },
          },
        };
      },
    },
  });
  const driftRes = await makeRequest(driftService.app, 'GET', '/api/v1/user/playlists/123/member-snapshot');
  assert.strictEqual(driftRes.status, 200);
  assert.strictEqual(driftRes.body.status, 'source_changed');
  assert.strictEqual(driftRes.body.error_code, 'TRACK_SEQUENCE_CHANGED');
  assert.strictEqual(driftRes.body.enumeration_complete, false);
});

test('GET /api/v1/user/playlists/:id/member-snapshot hot-reloads envFile and handles guest/versions/1000 cap', async () => {
  const os = require('os');
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'netease-snapshot-env-'));
  const envPath = path.join(tmpDir, '.env');
  try {
    fs.writeFileSync(envPath, 'FNMUSIC_MANUAL_SAVE_PLAYLIST_ENABLED=false\n', 'utf-8');
    let sdkAccount = { code: 200, account: { id: 999, anonimousUser: true }, profile: null };
    let playlistResp = {
      code: 200,
      playlist: {
        id: 555,
        trackCount: 1000,
        updateTime: 1700000000000,
        trackUpdateTime: 0,
        trackNumberUpdateTime: null,
        trackIds: Array.from({ length: 1000 }, (_, i) => ({ id: i + 1 })),
      },
    };
    const svc = createService({
      envFile: envPath,
      sdk: {
        user_account: async () => ({ body: sdkAccount }),
        playlist_detail: async () => ({ body: playlistResp }),
      },
    });

    const offRes = await makeRequest(svc.app, 'GET', '/api/v1/user/playlists/555/member-snapshot');
    assert.strictEqual(offRes.status, 503);
    assert.strictEqual(offRes.body.error, 'manifest_disabled');

    fs.writeFileSync(envPath, 'FNMUSIC_MANUAL_SAVE_PLAYLIST_ENABLED=true\nFNMUSIC_PLAYLIST_MANIFEST_READONLY=true\n', 'utf-8');
    const guestRes = await makeRequest(svc.app, 'GET', '/api/v1/user/playlists/555/member-snapshot');
    assert.strictEqual(guestRes.status, 200);
    assert.strictEqual(guestRes.body.status, 'not_logged_in');

    sdkAccount = { code: 200, account: { id: 888 }, profile: { userId: 888 } };
    const maxOkRes = await makeRequest(svc.app, 'GET', '/api/v1/user/playlists/555/member-snapshot');
    assert.strictEqual(maxOkRes.status, 200);
    assert.strictEqual(maxOkRes.body.status, 'complete');
    assert.strictEqual(maxOkRes.body.position_count, 1000);
    assert.deepStrictEqual(maxOkRes.body.source_versions, [['updateTime', 1700000000000]]);

    playlistResp = {
      code: 200,
      playlist: {
        id: 555,
        trackCount: 1001,
        updateTime: 1700000000000,
        trackIds: Array.from({ length: 1001 }, (_, i) => ({ id: i + 1 })),
      },
    };
    const overLimitRes = await makeRequest(svc.app, 'GET', '/api/v1/user/playlists/555/member-snapshot');
    assert.strictEqual(overLimitRes.status, 200);
    assert.strictEqual(overLimitRes.body.status, 'unsupported');
    assert.strictEqual(overLimitRes.body.error_code, 'POSITION_LIMIT_EXCEEDED');
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test('GET /api/v1/song/:id/url normalizes denied or null-url items to 404 while preserving 502 on bad status', async () => {
  const responses = {
    jymaster: { body: { code: 200, data: [{ id: 101, code: -110, url: null }] } },
    hires: { body: { code: 200, data: [{ id: 101, code: 403, url: '' }] } },
    lossless: { body: { code: 200, data: [{ id: 101, code: 200, url: null }] } },
    exhigh: { body: { code: 200, data: [{ id: 101, code: 200, url: 'https://cdn.test/101.mp3', br: 320000 }] } },
    standard: { body: { code: 200, data: [{ id: 101, code: 500, url: null }] } },
  };
  const svc = createService({
    sdk: {
      song_url_v1: async ({ level }) => responses[level],
    },
  });

  for (const lvl of ['jymaster', 'hires', 'lossless']) {
    const res = await makeRequest(svc.app, 'GET', `/api/v1/song/101/url?quality=${lvl}&purpose=download&fresh=1`);
    assert.strictEqual(res.status, 200);
    assert.strictEqual(res.body.data.code, 404);
    assert.strictEqual(res.body.data.url, null);
  }
  const exRes = await makeRequest(svc.app, 'GET', '/api/v1/song/101/url?quality=exhigh&purpose=download&fresh=1');
  assert.strictEqual(exRes.status, 200);
  assert.strictEqual(exRes.body.data.code, 200);
  assert.strictEqual(exRes.body.data.url, 'https://cdn.test/101.mp3');

  const badRes = await makeRequest(svc.app, 'GET', '/api/v1/song/101/url?quality=standard&fresh=1');
  assert.strictEqual(badRes.status, 502);
});

test('songs/detail, user/playlists tracks check VIP entitlement and public-playlists reports not_logged_in', async () => {
  const svc = createService({
    sdk: {
      login_status: async () => ({ body: { data: { profile: null } } }),
      song_detail: async () => ({
        body: {
          songs: [{ id: 10, name: 'VIP Song', ar: [{ name: 'A' }], al: { name: 'Al' }, dt: 180000, fee: 1 }],
          privileges: [{ id: 10, maxbr: 999000, plLevel: 'exhigh', fee: 1 }],
        },
      }),
      playlist_detail: async () => ({ body: { code: 401, playlist: null } }),
    },
  });
  const detailRes = await makeRequest(svc.app, 'GET', '/api/v1/songs/detail?ids=10');
  assert.strictEqual(detailRes.status, 200);
  assert.strictEqual(detailRes.body.data[0].playable_status, 'vip_required');

  const pubRes = await makeRequest(svc.app, 'GET', '/api/v1/public-playlists/999/tracks');
  assert.strictEqual(pubRes.status, 200);
  assert.strictEqual(pubRes.body.ok, false);
  assert.strictEqual(pubRes.body.error, 'not_logged_in');
  assert.strictEqual(pubRes.body.logged_in, false);
});
