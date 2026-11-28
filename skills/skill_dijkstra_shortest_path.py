# SKILL: skill_dijkstra_shortest_path
# DESKRIPSI: Skrip Python implementasi Algoritma Dijkstra untuk mencari shortest path pada graf berbobot lengkap dengan unit test assert.
# TAGS: graph, dsa, shortest-path, dijkstra, python
# DIPERBARUI: 2026-11-28T20:19:12

import heapq

def dijkstra(graph, start):
    """
    Menghitung jarak terpendek dari simpul 'start' ke semua simpul lain
    menggunakan algoritma Dijkstra.
    
    Graph direpresentasikan sebagai dictionary:
    {
        'A': {'B': 4, 'C': 2},
        'B': {'A': 4, 'C': 1, 'D': 5},
        ...
    }
    """
    distances = {node: float('inf') for node in graph}
    distances[start] = 0
    pq = [(0, start)]
    
    while pq:
        current_distance, current_node = heapq.heappop(pq)
        
        if current_distance > distances[current_node]:
            continue
            
        for neighbor, weight in graph[current_node].items():
            distance = current_distance + weight
            
            if distance < distances[neighbor]:
                distances[neighbor] = distance
                heapq.heappush(pq, (distance, neighbor))
                
    return distances

# --- UNIT TEST DENGAN ASSERT ---
if __name__ == "__main__":
    # Contoh graf berbobot
    sample_graph = {
        'A': {'B': 4, 'C': 2},
        'B': {'A': 4, 'C': 1, 'D': 5},
        'C': {'A': 2, 'B': 1, 'D': 8, 'E': 10},
        'D': {'B': 5, 'C': 8, 'E': 2},
        'E': {'C': 10, 'D': 2}
    }
    
    result = dijkstra(sample_graph, 'A')
    
    # Pengujian assert untuk memastikan jalur terpendek dihitung dengan benar
    print("Hasil Dijkstra dari A:", result)
    assert result['A'] == 0, "Jarak ke A harusnya 0"
    assert result['B'] == 3, f"Jarak ke B harusnya 3, didapat {result['B']}"  # A -> C (2) -> B (1) = 3
    assert result['C'] == 2, f"Jarak ke C harusnya 2, didapat {result['C']}"  # A -> C = 2
    assert result['D'] == 8, f"Jarak ke D harusnya 8, didapat {result['D']}"  # A -> C -> B -> D (3+5=8)
    assert result['E'] == 10, f"Jarak ke E harusnya 10, didapat {result['E']}" # A -> C -> B -> D -> E (8+2=10)
    
    print("SEMUA UNIT TEST DIJKSTRA BERHASIL DILEWATI (PASSED)!")
