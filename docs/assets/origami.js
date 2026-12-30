// 每个纸面由三个顶点定义。前两个顶点构成折痕，渐变沿折痕的法线展开。
const faces = [];
function paper(a, b, c, colors, hinge) {
  faces.push({ points: [a, b, c], colors: colors.split(" ").map(hex => "#" + hex), hinge });
}

// 尾羽、后翼、躯干、前翼依次覆盖。铰链两端的点固定在躯干上。
const shoulder = [339, 242];
const back = [400, 216];
const hip = [290, 277];
const tail = [hip, shoulder, -1.35];
const farWing = [shoulder, back, -1.73];
const wing = [[304, 210], [369, 240], 1.85];

paper([120, 370], [184, 457], [345, 248], "a44200 e49304 faa500", tail);
paper([184, 457], [337, 263], [159, 413], "ffe466 f7a906 9d4004", tail);
paper([159, 413], [338, 256], [135, 390], "a94200 f69200 ffdf3a", tail);
paper([135, 390], [345, 236], [11, 425], "ffe041 ffcd13 ffb300", tail);
paper([11, 425], [300, 213], [345, 236], "ffea65 ffd51d d97500", tail);
paper([11, 425], [345, 236], [135, 390], "fff17b ffca06 d27003", tail);

paper([260, 23], [404, 110], back, "854119 47210f 1e0e06", farWing);
paper([260, 23], back, [312, 128], "b86a0a 834100 411709", farWing);
paper([260, 23], [312, 128], [288, 92], "e7a01b 874300", farWing);
paper([273, 76], [405, 158], back, "9a5308 532200 301405", farWing);
paper([273, 76], back, [337, 184], "c97910 6c3104 2b1106", farWing);
paper([404, 110], back, [440, 167], "4b2009 a65209 e89e1e", farWing);
paper([440, 167], back, shoulder, "8f3d00 48220c 220d04", farWing);

// 保留头部原有的折线和轮廓，前端两片纸沿公共边使用相同的黄色。
const throat = [474, 198];
const crown = [486, 132];
const temple = [533, 147];
const bill = [566, 179];
paper(hip, [183, 315], [274, 214], "6d2e00 a95200 f6ad00");
paper([184, 315], [274, 214], shoulder, "fbb000 db7100 8a3b04");
paper(hip, [361, 280], shoulder, "ffce0b b35400 572304");
paper([361, 280], throat, shoulder, "ffeb71 ffcc08 d47300");
paper(shoulder, throat, crown, "d77500 ffb809 ffde20");
paper([361, 280], crown, throat, "fff483 ffdf19 d57800");
paper(crown, throat, [513, 175], "ffe552 ffb900 b95d02");
paper(crown, temple, [513, 175], "fff68d ffe03b feb309");
paper([513, 175], bill, temple, "ffb908 ffe030 fff690");
paper([513, 175], bill, [519, 185], "ffb908 ffb908 ffb808");
paper([513, 175], throat, [519, 185], "ffca0b fff6a4");

// 翼面沿翼根折叠，每一片羽毛的亮面与暗面相接。
const elbow = [301, 132];
const wrist = [369, 240];
paper([67, 2], elbow, wrist, "fff37a ffdb18 e99200", wing);
paper([67, 2], wrist, [114, 94], "aa4900 ef8a00 ffbc00", wing);
paper([67, 2], [114, 94], [161, 112], "ffef68 f4af01 b95500", wing);
paper([81, 65], [269, 157], wrist, "ffed67 ffb600 e88100", wing);
paper([81, 65], wrist, [132, 134], "8d3500 dc7300 ffbd00", wing);
paper([119, 125], [266, 171], wrist, "fff46a ffca04 de6f00", wing);
paper([119, 125], wrist, [179, 190], "7d2e00 cf6500 ffad00", wing);
paper([158, 178], [266, 193], wrist, "ffea48 ffc000 f69000", wing);
paper([158, 178], wrist, [218, 219], "ffa300 ce5300 6f2300", wing);
paper([188, 220], [280, 213], shoulder, "fff470 f8ae00 ce5700", wing);
paper([188, 220], shoulder, [241, 254], "f3a400 b84d00 773100", wing);
paper(elbow, wrist, [268, 177], "fff672 ffc814 ee8a00", wing);
paper([268, 177], wrist, [297, 231], "ffed67 f6aa00 b45100", wing);
paper([297, 231], wrist, [341, 278], "d57a00 a74e01 6c2d00", wing);
paper([341, 278], [405, 215], wrist, "ffc70c ffe644 fff798");
paper(wrist, crown, [405, 215], "ffec5e ffd417 f2a200");

// 绕折痕旋转，再作透视投影。折叠角由页面进度给出，不累积帧间误差。
function project([x, y], hinge, fold) {
  if (!hinge || !fold) return [x, y];
  const [[ax, ay], [bx, by], limit] = hinge;
  const length = Math.hypot(bx - ax, by - ay);
  const nx = (ay - by) / length, ny = (bx - ax) / length;
  const d = (x - ax) * nx + (y - ay) * ny;
  const shift = d * (Math.cos(fold * limit) - 1);
  const scale = 1050 / (1050 - d * Math.sin(fold * limit));
  return [ax + (x - ax + nx * shift) * scale, ay + (y - ay + ny * shift) * scale];
}

function polygon(path, [[x, y], [u, v], [w, z]]) {
  path.moveTo(x, y);
  // 统一绕向，使重叠区域的投影不会相互抵消。
  if ((u - x) * (z - y) < (v - y) * (w - x)) {
    path.lineTo(w, z);
    path.lineTo(u, v);
  } else {
    path.lineTo(u, v);
    path.lineTo(w, z);
  }
  path.closePath();
}

// 终点是标志的四条折带。沿轮廓两侧交替取点，连续三个点恰好对应一个纸面。
const bands = new Map([
  [tail, [[25,469],[90,460],[89,405],[158,430],[148,345],[211,374],[196,296],[230,331]]],
  [farWing, [[198,64],[285,65],[374,241],[466,241],[314,301],[371,336],[198,417],[284,415],[254,417]]],
  [wing, [[3,1],[4,55],[59,56],[29,106],[109,94],[89,157],[180,126],[176,191],
    [246,157],[239,222],[290,189],[270,255],[312,232],[277,285],[300,281],[278,307]]],
  [undefined, [[23,139],[30,172],[69,169],[56,217],[125,196],[110,261],[193,222],
    [166,283],[235,243],[200,297],[259,285],[227,328],[247,329],[227,345],[216,367]]]
]);
for (const face of faces) {
  const band = bands.get(face.hinge);
  face.target = band.slice(0, 3);
  band.shift();
}

export function drawBird(ctx, fold, gather, pixelScale) {
  const silhouette = new Path2D();
  const mesh = faces.map(({ points, hinge, target }) => {
    const projected = points.map((point, i) => {
      const [x, y] = project(point, hinge, fold);
      const [tx, ty] = target[i];
      return [x + (tx + 54 - x) * gather, y + (ty - 9 - y) * gather];
    });
    polygon(silhouette, projected);
    return projected;
  });
  ctx.save();
  ctx.fillStyle = "#b36500";
  ctx.shadowColor = "#78310070";
  ctx.shadowBlur = 18 * pixelScale;
  ctx.shadowOffsetX = -12 * pixelScale;
  ctx.shadowOffsetY = 22 * pixelScale;
  ctx.fill(silhouette);
  ctx.restore();
  mesh.forEach((points, i) => {
    const [[x, y], [u, v], [w, z]] = points;
    const t = ((w - x) * (u - x) + (z - y) * (v - y)) / ((u - x) ** 2 + (v - y) ** 2);
    const fill = ctx.createLinearGradient(x + t * (u - x), y + t * (v - y), w, z);
    const { colors } = faces[i];
    colors.forEach((color, j) => fill.addColorStop(j / (colors.length - 1), color));
    const path = new Path2D();
    polygon(path, points);
    ctx.fillStyle = ctx.strokeStyle = fill;
    ctx.lineWidth = .65;
    ctx.stroke(path);
    ctx.fill(path);
  });
}

// 沿最长边递归切分，保留折痕和每个纸面的配色。
export function cutBird() {
  const pieces = [];
  const length = (a, b) => (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2;
  function split(a, b, c, colors) {
    const ab = length(a, b), bc = length(b, c), ca = length(c, a);
    if (bc > ab && bc >= ca) return split(b, c, a, colors);
    if (ca > ab) return split(c, a, b, colors);
    if (ab > 17 ** 2) {
      const mid = [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2];
      split(a, mid, c, colors);
      split(mid, b, c, colors);
    } else {
      const x = (a[0] + b[0] + c[0]) / 3, y = (a[1] + b[1] + c[1]) / 3;
      pieces.push({ x, y, points: [a, b, c].map(([u, v]) => [u - x, v - y]), colors });
    }
  }
  for (const { points, colors } of faces) split(...points, colors);
  return pieces;
}
