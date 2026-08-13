from azure.identity import DefaultAzureCredential
from azure.ai.projects import AIProjectClient

pj_endpoint = "https://fdry0803-jpe.services.ai.azure.com/api/projects/proj-first-agent"
pj_client = AIProjectClient(
    credential = DefaultAzureCredential(),
    endpoint = pj_endpoint
)

chat_client = pj_client.get_openai_client()
user_prompt = input("Enter a question: ")

response = chat_client.chat.completions.create(
    model = "gpt-5-mini",
    messages = [
        {"role": "system", "content": "You are a helpful assistant."},
        {"role": "user", "content": user_prompt}
    ]
)
print("Response from the model:")
print(response.choices[0].message.content)

connections = pj_client.connections
print("List all connections:")
for con in connections.list():
    print(con)
    print(f"{con.name} ({con.type})")