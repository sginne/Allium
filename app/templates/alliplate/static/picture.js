const picker = document.getElementById("imageFile");
const preview = document.getElementById("preview");

function showPreview() {
    const file = picker.files[0];
    if (!file || file.size > 4 * 1024 * 1024) {
        preview.hidden = true;
        return;
    }
    const reader = new FileReader();
    reader.addEventListener("load", () => {
        preview.src = reader.result;
        preview.hidden = false;
    });
    reader.readAsDataURL(file);
}

picker.addEventListener("change", showPreview);
document.addEventListener("paste", (event) => {
    const files = event.clipboardData.files;
    if (files.length === 1 && files[0].type.startsWith("image/")) {
        picker.files = files;
        showPreview();
        event.preventDefault();
    }
});
