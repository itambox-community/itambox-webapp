module.exports = {
  plugins: [
    require('autoprefixer'),
    // cssnano 10 runs the default preset when the preset option is omitted.
    require('cssnano')(),
  ],
};
