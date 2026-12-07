// SPDX-License-Identifier: GPL-3.0-only
import { execFileSync } from 'node:child_process';
import { mkdirSync, writeFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import path from 'node:path';

const [projectArg, uiArg, outputArg] = process.argv.slice(2);
const project = path.resolve(projectArg);
const ui = path.resolve(uiArg);
const output = path.resolve(outputArg);
const uiSource = path.join(ui, 'src');
const buildTools = path.resolve(process.env.PUDDING_BUILD_TOOLS || path.join(ui, '..', '..'));
const requireTools = createRequire(path.join(buildTools, 'package.json'));
const esbuild = requireTools('esbuild');
const git = args => execFileSync('git', ['-C', ui, ...args], { encoding: 'utf8' });
const revision = git(['rev-parse', 'HEAD']).trim();
const dirty = new Set(git(['diff', '--name-only', 'HEAD', '--', 'src']).trim().split('\n'));
const relativeUi = filename => path.relative(ui, filename).split(path.sep).join('/');

const { metafile } = await esbuild.build({
  absWorkingDir: project,
  entryPoints: [path.join(project, 'panel/web/main.jsx')],
  outfile: path.join(output, 'web/assets/app.js'),
  assetNames: '[name]-[hash]',
  bundle: true,
  jsx: 'automatic',
  format: 'esm',
  platform: 'browser',
  target: 'chrome110',
  resolveExtensions: ['.tsx', '.ts', '.jsx', '.js', '.json'],
  nodePaths: [path.join(ui, 'node_modules'), path.join(buildTools, 'node_modules')],
  minify: true,
  legalComments: 'eof',
  loader: { '.woff2': 'file', '.txt': 'file', '.png': 'file', '.ico': 'file', '.svg': 'file' },
  metafile: true,
  plugins: [{
    name: 'pudding-ui-source',
    setup(build) {
      build.onResolve({ filter: /^@pudding\/ui\// }, args => {
        const module = args.path.slice('@pudding/ui/'.length);
        return build.resolve(`./${module}`, { resolveDir: uiSource, kind: args.kind });
      });
      build.onResolve({ filter: /^\.\/fonts\.css$/ }, () => ({ path: path.join(ui, 'dist/fonts.css') }));
      build.onLoad({ filter: /\.(tsx?|css)$/ }, args => {
        const file = relativeUi(args.path);
        if (!dirty.has(file)) return;
        const loader = file.endsWith('.module.css') ? 'local-css' : path.extname(file).slice(1);
        return { contents: git(['show', `${revision}:${file}`]), resolveDir: path.dirname(args.path), loader };
      });
    },
  }],
});

const usedSources = Object.keys(metafile.inputs).map(file => relativeUi(path.resolve(project, file)))
  .filter(file => file.startsWith('src/')).sort();
const builtAssets = Object.keys(metafile.outputs)
  .map(file => path.relative(output, path.resolve(project, file)).split(path.sep).join('/'))
  .sort();
mkdirSync(output, { recursive: true });
writeFileSync(path.join(output, 'pudding-ui-source.json'), JSON.stringify({
  repository: 'https://github.com/Pudding-Player/Pudding-UI', revision, files: usedSources,
  assets: builtAssets,
}, null, 2) + '\n');
