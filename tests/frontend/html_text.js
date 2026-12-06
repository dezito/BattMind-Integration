// The text of rendered card HTML, for the tests' own output (not a sanitizer: nothing here goes back into a page).
// Tags are removed until none is left, because one pass can join the pieces around a removed tag into a new one
// (CodeQL js/incomplete-multi-character-sanitization).
const htmlText = (html, by = ' ') => {
  let text = String(html);
  let previous;
  do {
    previous = text;
    text = text.replace(/<[^>]+>/g, by);
  } while (text !== previous);
  return text;
};

module.exports = { htmlText };
