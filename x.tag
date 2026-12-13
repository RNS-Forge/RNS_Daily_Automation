// Open X Home page in Chrome
https://x.com/home

// Wait for X Home timeline and inline "What's happening?" box to load
wait 10

// Step 1: Click the "What's happening?" <textarea> on Home
click //main//textarea[@aria-multiline='true']
wait 1

// Step 2: Confirm the <textarea> is clicked/focused in the DOM before typing
dom var el = document.querySelector('main textarea[aria-multiline="true"]'); if (el && document.activeElement !== el) { el.click(); el.focus(); } return (el && document.activeElement === el) ? 'TEXTBOX_CLICKED' : 'TEXTBOX_NOT_FOCUSED';
echo Focus status: `dom_result`

// Step 3: Type the post text into the confirmed <textarea>
type //main//textarea[@aria-multiline='true'] as Hello, this is RNS. Building agentic AI systems every day.

wait 2

// Add the image via CSS selector (TagUI `upload` requires CSS, not XPath, and \\ in Windows paths)
upload main div[data-truncated-item] input[type=file] as C:\\Users\\6point3_FA0018\\Downloads\\Gemini_Generated_Image_ypyzt7ypyzt7ypyz.png

// Wait 20 seconds for the image upload preview before posting
wait 20
dom var hasImg = !!document.querySelector('main img[src^="blob:"], main button[aria-label*="Remove"], main button[aria-label*="Edit"], main [data-testid="attachments"]'); return hasImg ? 'IMAGE_ATTACHED' : 'IMAGE_NOT_ATTACHED';
echo Image status: `dom_result`

// Only click Post if image attached cleanly
if dom_result equals to 'IMAGE_ATTACHED'
    click (//main//*[@data-testid='tweetButtonInline'] | //main//button[normalize-space(.)='Post'])[1]
    wait 3
    echo Post published successfully