const searchForm = document.querySelector("[data-draw-search]");
const zipInput = document.querySelector("#draw-zip");
const searchResult = document.querySelector("[data-draw-search-result]");
const centerList = document.querySelector("[data-draw-centers]");
const centers = Array.from(centerList.children);
const distances = centers.map(center => center.querySelector("[data-distance]").textContent);

searchForm.addEventListener("submit", event => {
    event.preventDefault();
    const zip = zipInput.value;
    // Rotate the sample results without sending the ZIP to a server.
    const first = Number(zip.at(-1)) % centers.length;
    const nearby = centers.slice(first).concat(centers.slice(0, first));
    nearby.forEach((center, index) => {
        center.querySelector("[data-distance]").textContent = distances[index];
        centerList.append(center);
    });
    searchResult.textContent = `${centers.length} sample centers near ${zip}`;
});
